"""LiteLLM gateway: which model each agent uses and how much a run may spend are decided in the LiteLLM Admin UI.

- Agents name a LiteLLM model (`ci-coder`, `ci-analyst`, ...). LiteLLM's Models page decides which real model
  that is, so a model change is an edit in the UI.
- Every run gets one virtual key ("ticket-14 · 3f2a9c1b0e") in the team `change-intelligence`, linked to the budget
  `ci-ticket-run`. The budget's amount is copied onto the key as its own max budget when the key is made: LiteLLM
  enforces only a key's own limit, never one it would inherit through budget_id. So editing the budget in the UI
  changes the limit of runs started afterwards; a running run's limit is raised on its key (Virtual Keys page).
  Whoever starts a run in Backstage may pick another amount for that run (budget_choices, at most
  CI_MAX_RUN_BUDGET_USD); it is put on the key the same way.
  LiteLLM refuses calls beyond it, and the run pauses until someone raises that key's limit and clicks Resume.
- Calls still use the user's Claude subscription: Claude Code sends its login token, LiteLLM forwards it to
  Anthropic; the virtual key travels in `x-litellm-api-key` and only decides budget and access.
- Cost comes from LiteLLM's spend logs (one row per call, with the Claude session id). Claude Code cannot price
  LiteLLM's model names and reports a guess.

`CI_LLM_GATEWAY=off` restores the old behaviour (Claude Code directly, budgets from CI_*_BUDGET_USD).
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import httpx

URL = os.environ.get("CI_LITELLM_URL", "http://127.0.0.1:4000").rstrip("/")
TEAM = os.environ.get("CI_LITELLM_TEAM", "change-intelligence")
BUDGET_ID = os.environ.get("CI_LITELLM_BUDGET", "ci-ticket-run")
ASSISTANT_BUDGET_ID = os.environ.get("CI_LITELLM_ASSISTANT_BUDGET", "ci-assistant-question")   # one AI Assistant answer
SECRETS_FILE = Path(os.environ.get("CI_LITELLM_SECRETS", Path.home() / ".ax-demo-secrets" / "litellm.env"))
KEYS_FILE = "llm_gateway_keys.json"        # run id -> virtual key secret (kept out of the run JSON the API returns)
BUDGET_RE = __import__("re").compile(r"budget has been exceeded|budget_exceeded|ExceededBudget", __import__("re").I)

# What `gateway-setup` creates when it is missing. After that the UI is the source of truth.
DEFAULT_MODELS = {
    "ci-orchestrator": "anthropic/claude-haiku-5-5", "ci-validator": "anthropic/claude-haiku-5-5",
    "ci-analyst": "anthropic/claude-haiku-5-5", "ci-architect": "anthropic/claude-haiku-5-5",
    "ci-qa": "anthropic/claude-haiku-5-5", "ci-reviewer": "anthropic/claude-haiku-5-5",
    "ci-coder": "anthropic/claude-haiku-5-5", "ci-code-reviewer": "anthropic/claude-sonnet-5-5",
    "ci-assistant": "anthropic/claude-haiku-5-5",
}
DEFAULT_BUDGET_USD = 2.60                  # the old analysis ($1.00) + Phase 2 ($1.60) caps, per run
DEFAULT_ASSISTANT_BUDGET_USD = 0.25        # per AI Assistant question
MAX_RUN_BUDGET_USD = float(os.environ.get("CI_MAX_RUN_BUDGET_USD", "10"))   # the most one run may be given from Backstage
PRESETS_USD = (1.0, 5.0, 10.0)             # offered next to the budget's own amount


def budget_choices(default: float | None) -> list[float]:
    """The amounts Backstage offers when starting a run: a few presets and the budget's amount, up to the maximum."""
    amounts = set(PRESETS_USD) | ({round(float(default), 2)} if default else set())
    return sorted(a for a in amounts if 0 < a <= MAX_RUN_BUDGET_USD)


class GatewayError(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get("CI_LLM_GATEWAY", "on").strip().lower() not in ("off", "0", "false", "no")


def budget_exceeded(text: str | None) -> str | None:
    """LiteLLM's refusal comes back through Claude Code as the session's reply ("API Error: 422 Budget has been
    exceeded! ..."); return that reply when it is one."""
    return text.strip()[:300] if text and BUDGET_RE.search(text) and len(text) < 600 else None


def _master_key() -> str | None:
    for name in ("CI_LITELLM_MASTER_KEY", "LITELLM_MASTER_KEY"):
        if os.environ.get(name):
            return os.environ[name]
    try:
        for line in SECRETS_FILE.read_text().splitlines():
            k, _, v = line.partition("=")
            if k.strip() in ("LITELLM_MASTER_KEY", "CI_LITELLM_MASTER_KEY") and v.strip():
                return v.strip().strip('"\'')
    except OSError:
        pass
    return None


class Gateway:
    def __init__(self, data_dir: Path, url: str = URL, master_key: str | None = None, transport=None,
                 log_wait_s: float = 20.0):
        self.url, self.data_dir = url, Path(data_dir)
        self.master_key = master_key or _master_key()
        if not self.master_key:
            raise GatewayError(f"no LiteLLM master key: set CI_LITELLM_MASTER_KEY or LITELLM_MASTER_KEY in {SECRETS_FILE}")
        self._transport, self.log_wait_s = transport, log_wait_s
        self._lock = threading.Lock()
        self._team_id: str | None = None

    # ── HTTP ────────────────────────────────────────────────────
    def _req(self, method: str, path: str, **kw):
        try:
            with httpx.Client(base_url=self.url, timeout=20, transport=self._transport,
                              headers={"Authorization": f"Bearer {self.master_key}"}) as c:
                r = c.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise GatewayError(f"LiteLLM at {self.url} is not reachable ({e.__class__.__name__}). Start it with "
                               "agent-factory/litellm-proxy/start.sh, or set CI_LLM_GATEWAY=off") from e
        if r.status_code >= 400:
            try:
                msg = r.json().get("error", {})
                msg = msg.get("message", msg) if isinstance(msg, dict) else msg
            except ValueError:
                msg = r.text
            raise GatewayError(f"LiteLLM {method} {path} failed ({r.status_code}): {str(msg)[:300]}")
        return r.json() if r.content else None

    # ── setup (also what the UI shows) ──────────────────────────
    def team_id(self) -> str:
        if self._team_id is None:
            teams = self._req("GET", "/team/list") or []
            t = next((t for t in teams if t.get("team_alias") == TEAM), None)
            if t is None:
                raise GatewayError(f"LiteLLM has no team '{TEAM}'. Run: python -m changeintel gateway-setup")
            self._team_id = t["team_id"]
        return self._team_id

    def models(self) -> dict[str, str]:
        """LiteLLM model name -> the real model behind it (as set on the UI's Models page)."""
        data = (self._req("GET", "/model/info") or {}).get("data", [])
        return {m["model_name"]: (m.get("litellm_params") or {}).get("model", "") for m in data}

    def setup(self, models: dict[str, str] | None = None, budget_usd: float = DEFAULT_BUDGET_USD) -> list[str]:
        """Create what is missing (models, the per-run budget, the team). Never changes what already exists:
        once created, these are edited in the UI."""
        done, models = [], models or DEFAULT_MODELS
        have = self.models()
        for name, real in models.items():
            if name not in have:
                self._req("POST", "/model/new", json={"model_name": name, "litellm_params": {"model": real},
                                                       "model_info": {"description": f"Change Intelligence: {name[3:]}"}})
                done.append(f"model {name} -> {real}")
        budgets = self._req("GET", "/budget/list") or []
        if not any(b.get("budget_id") == BUDGET_ID for b in budgets):
            self._req("POST", "/budget/new", json={"budget_id": BUDGET_ID, "max_budget": budget_usd})
            done.append(f"budget {BUDGET_ID} = ${budget_usd:.2f} per run")
        if not any(b.get("budget_id") == ASSISTANT_BUDGET_ID for b in budgets):
            self._req("POST", "/budget/new", json={"budget_id": ASSISTANT_BUDGET_ID,
                                                    "max_budget": DEFAULT_ASSISTANT_BUDGET_USD})
            done.append(f"budget {ASSISTANT_BUDGET_ID} = ${DEFAULT_ASSISTANT_BUDGET_USD:.2f} per question")
        teams = self._req("GET", "/team/list") or []
        team = next((t for t in teams if t.get("team_alias") == TEAM), None)
        if team is None:
            team = self._req("POST", "/team/new", json={"team_alias": TEAM, "models": sorted(models)})
            done.append(f"team {TEAM}")
        else:
            missing = sorted(set(models) - set(team.get("models") or []))
            if missing:
                self._req("POST", "/team/update", json={"team_id": team["team_id"],
                                                         "models": sorted(set(team.get("models") or []) | set(models))})
                done.append(f"team {TEAM}: allowed {', '.join(missing)}")
        self._team_id = team["team_id"]
        return done

    # ── per run ─────────────────────────────────────────────────
    def _keys(self) -> dict:
        try:
            return json.loads((self.data_dir / KEYS_FILE).read_text())
        except (OSError, ValueError):
            return {}

    def _save_secret(self, run_id: str, secret: str) -> None:
        keys = self._keys()
        keys[run_id] = secret
        p = self.data_dir / KEYS_FILE
        p.write_text(json.dumps(keys))
        p.chmod(0o600)

    def run_key(self, run: dict) -> str:
        """The run's virtual key (created on first use; Phase 2, repairs and resumes use the same one)."""
        with self._lock:
            secret = self._keys().get(run["id"])
            if secret and run.get("llm_gateway"):
                return secret
            alias = f"ticket-{run.get('ticket_id')} · {run['id']}"
            limit = float(run["budget_usd"]) if run.get("budget_usd") else self.run_limit()   # chosen when started
            k = self._req("POST", "/key/generate", json={
                "key_alias": alias, "team_id": self.team_id(), "budget_id": BUDGET_ID, "max_budget": limit,
                "metadata": {"app": "change-intelligence", "ticket": str(run.get("ticket_id")), "run_id": run["id"]}})
            self._save_secret(run["id"], k["key"])
            run["llm_gateway"] = {"key_alias": alias, "token": k.get("token") or k.get("token_id"),
                                  "budget_id": BUDGET_ID, "max_budget": limit, "team": TEAM, "created_at": time.time()}
            return k["key"]

    def run_limit(self) -> float:
        """What one run may spend: the amount of the budget `ci-ticket-run`, as set in the UI right now. Refuses to
        hand out a key without a limit (LiteLLM would let it spend without end)."""
        rows = self._req("POST", "/budget/info", json={"budgets": [BUDGET_ID]}) or []
        limit = next((b.get("max_budget") for b in rows if b.get("budget_id") == BUDGET_ID), None)
        if limit is None:
            raise GatewayError(f"LiteLLM budget '{BUDGET_ID}' is missing or has no amount; set it on the Budgets page "
                               "or run: python -m changeintel gateway-setup")
        return float(limit)

    def session_env(self, run: dict, model: str) -> dict[str, str]:
        """Environment for one Claude Code session of this run. Background calls Claude Code makes on its own
        (titles, summaries) use the session's model, so they go through the same key and budget."""
        return {"ANTHROPIC_BASE_URL": self.url,
                "ANTHROPIC_CUSTOM_HEADERS": f"x-litellm-api-key: Bearer {self.run_key(run)}",
                "ANTHROPIC_SMALL_FAST_MODEL": model, "ANTHROPIC_DEFAULT_HAIKU_MODEL": model}

    def _secret(self, run: dict) -> str | None:
        return self._keys().get(run["id"]) if run.get("llm_gateway") else None

    def budget(self, run: dict) -> dict | None:
        """{spend, max_budget, remaining, key_alias, blocked} for the run's key; None when it has none."""
        secret = self._secret(run)
        if not secret:
            return None
        info = (self._req("GET", "/key/info", params={"key": secret}) or {}).get("info") or {}
        limit = info.get("max_budget")
        if limit is None and info.get("budget_id"):
            rows = self._req("POST", "/budget/info", json={"budgets": [info["budget_id"]]}) or []
            limit = next((b.get("max_budget") for b in rows if b.get("budget_id") == info["budget_id"]), None)
        spend = float(info.get("spend") or 0)
        return {"key_alias": info.get("key_alias") or run["llm_gateway"]["key_alias"], "spend": round(spend, 6),
                "max_budget": limit, "remaining": None if limit is None else round(max(0.0, limit - spend), 6),
                "blocked": bool(info.get("blocked")), "budget_id": info.get("budget_id")}

    def session_costs(self, run: dict, wait_for: str | None = None) -> dict[str, float]:
        """Cost per Claude session id from LiteLLM's spend logs. LiteLLM writes the logs in batches, so with
        `wait_for` this waits (bounded) until that session appears and its total stops changing."""
        secret = self._secret(run)
        if not secret:
            return {}
        deadline, last = time.time() + (self.log_wait_s if wait_for else 0), None
        while True:
            rows = self._req("GET", "/spend/logs", params={"api_key": secret}) or []
            out: dict[str, float] = {}
            for r in rows:
                sid = r.get("session_id")
                if sid:
                    out[sid] = round(out.get(sid, 0.0) + float(r.get("spend") or 0), 6)
            if not wait_for or (wait_for in out and out == last) or time.time() >= deadline:
                return out
            last = out
            time.sleep(min(3.0, self.log_wait_s / 4 or 0.01))

    # ── per AI Assistant question ───────────────────────────────
    def question_key(self, qid: str, user: str) -> str:
        """A key for one question, limited to the amount of the budget `ci-assistant-question` (set in the UI).
        It is blocked as soon as the answer is written (`block`), and never stored."""
        rows = self._req("POST", "/budget/info", json={"budgets": [ASSISTANT_BUDGET_ID]}) or []
        limit = next((b.get("max_budget") for b in rows if b.get("budget_id") == ASSISTANT_BUDGET_ID), None)
        if limit is None:
            raise GatewayError(f"LiteLLM budget '{ASSISTANT_BUDGET_ID}' is missing or has no amount; set it on the "
                               "Budgets page or run: python -m changeintel gateway-setup")
        k = self._req("POST", "/key/generate", json={
            "key_alias": f"assistant · {user} · {qid}", "team_id": self.team_id(), "budget_id": ASSISTANT_BUDGET_ID,
            "max_budget": float(limit), "models": ["ci-assistant"],
            "metadata": {"app": "change-intelligence", "purpose": "ai-assistant", "user": user, "question": qid}})
        return k["key"]

    def key_env(self, secret: str, model: str) -> dict[str, str]:
        return {"ANTHROPIC_BASE_URL": self.url, "ANTHROPIC_CUSTOM_HEADERS": f"x-litellm-api-key: Bearer {secret}",
                "ANTHROPIC_SMALL_FAST_MODEL": model, "ANTHROPIC_DEFAULT_HAIKU_MODEL": model}

    def key_spend(self, secret: str) -> float | None:
        info = (self._req("GET", "/key/info", params={"key": secret}) or {}).get("info") or {}
        return None if info.get("spend") is None else round(float(info["spend"]), 6)

    def block(self, secret: str) -> None:
        self._req("POST", "/key/block", json={"key": secret})

    def close(self, run: dict) -> None:
        """Block the run's key once the run is over (rejected, or its pull request is created)."""
        secret = self._secret(run)
        if secret:
            self._req("POST", "/key/block", json={"key": secret})
            run["llm_gateway"]["closed_at"] = time.time()


# The service has one gateway; tests install their own with `install()`.
_current: Gateway | None = None


def get(data_dir: Path | None = None) -> Gateway | None:
    """The gateway when CI_LLM_GATEWAY is on (created on first use), else None."""
    global _current
    if not enabled():
        return None
    if _current is None:
        if data_dir is None:
            return None
        _current = Gateway(data_dir)
    return _current


def install(gw: Gateway | None) -> None:
    global _current
    _current = gw
