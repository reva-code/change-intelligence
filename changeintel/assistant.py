"""The AI Assistant behind Backstage's "AI Assistant" page: answers questions with clickable sources.

One question = one short Claude session:

  1. semantic search runs first (free, local embeddings) and its best hits go into the prompt;
  2. the agent may look further with this engine's read-only MCP server (stdio): semantic_search, catalog_entity,
     code_details, what_breaks, run_summary, ..., at most MAX_TOOL_CALLS calls. Anything else (built-in tools, any
     other MCP server) is denied by the PreToolUse hook, on top of the allowlist. Backstage's own mcp-actions is not
     used: it needs a token that may be passed on to the catalog, i.e. one that could also register entities, while
     the engine's token may only read the catalog;
  3. it cites what it used as [[ref]] (refs come from search hits and tool output); refs are turned into links here,
     on the server, so a link always points at something that exists. A ref that cannot be resolved becomes plain
     text, and so does any link or URL the model writes itself that no tool gave it.

Budget: with the LiteLLM gateway on, every question gets its own virtual key limited to the budget
`ci-assistant-question` (set in the LiteLLM UI) on the model `ci-assistant`; the key is blocked once the answer is
written. Without the gateway the SDK's own max_budget_usd caps it. Nothing is stored: follow-up questions send the
conversation along. Each question is one Langfuse trace (environment "change-intelligence-assistant"), its tool calls
are child spans, and the MCP server's own tool traces join the same session.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from . import tracing

log = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MODEL = "ci-assistant"                          # a LiteLLM model name: which real model it is is set in the UI
DIRECT_MODEL = os.environ.get("CI_ASSISTANT_MODEL", "haiku")   # with the gateway off
DIRECT_BUDGET_USD = float(os.environ.get("CI_ASSISTANT_BUDGET_USD", "0.25"))
MAX_TOOL_CALLS = int(os.environ.get("CI_ASSISTANT_MAX_TOOLS", "6"))
MAX_TURNS = MAX_TOOL_CALLS + 4
TIMEOUT_S = float(os.environ.get("CI_ASSISTANT_TIMEOUT_S", "150"))
TRACE_ENV = "change-intelligence-assistant"
PRE_SEARCH_K = 8

CI_TOOLS = ("semantic_search", "catalog_entity", "find_code", "code_details", "what_breaks", "tests_covering", "repo_overview",
            "list_runs", "run_summary", "run_document")

CITE_RE = re.compile(r"\[\[([a-z]+:[^\]|]+?)(?:\|([^\]]+))?\]\]")
LINK_RE = re.compile(r"(?<!!)\[([^\]]+)\]\(([^)\s]+)\)")
BARE_URL_RE = re.compile(r"(?<![(<`])\bhttps?://[^\s)>\]`]+")
URL_IN_TEXT_RE = re.compile(r"https?://[^\s\"'<>)\]`\\]+")

SYSTEM_PROMPT = f"""You are the AI Assistant of the developer portal (Backstage). You answer questions about the
subscription-engine code base (Java/Spring services), the Change Intelligence analysis runs for Azure DevOps tickets,
the Backstage software catalog (systems, components, APIs, resources, teams) and TechDocs.

Rules:
- You can only read. You cannot start runs, change code, register entities or change anything. If asked to, say so
  and point to where a person can do it.
- Base every statement on the search results below or on tool output. If they do not answer the question, say what
  you could not find instead of guessing.
- Cite sources as [[ref]] right after the statement they support, with refs exactly as given:
  search hits carry a `ref`; code from find_code / code_details / what_breaks is [[code:<id>]]; a run is
  [[run:<run id>]]; a catalog entity (catalog_entity gives its ref) is [[catalog:<kind>:<namespace>/<name>]].
  Optionally give a label: [[ref|label]]. Never write URLs or Markdown links yourself; refs become links.
  Cite each source once, where it first supports a statement; do not repeat the same ref on every line.
- To look closer at a search hit, pass its ref as it is (e.g. "code:method:...") to code_details, what_breaks or
  tests_covering; do not shorten it.
- If the code does not do what the question assumes, say so in the first sentence, then show the closest code and
  what depends on it.
- Use at most {MAX_TOOL_CALLS} tool calls; start with what the search results already give you.
- Answer in Markdown, short: a direct answer first, then the supporting detail as a few bullets."""


class AssistantError(RuntimeError):
    def __init__(self, message: str, status: int = 503):
        super().__init__(message)
        self.status = status


# ── one agent session ─────────────────────────────────────────────────
@dataclass
class AgentConfig:
    system_prompt: str
    prompt: str
    model: str
    mcp_servers: dict
    allowed_tools: list[str]
    recorder: "Recorder"
    max_turns: int = MAX_TURNS
    max_budget_usd: float | None = None
    env: dict = field(default_factory=dict)


@dataclass
class AgentResult:
    ok: bool
    text: str
    cost_usd: float = 0.0
    session_id: str | None = None
    subtype: str = ""


class AssistantRunner(Protocol):
    def run(self, cfg: AgentConfig) -> AgentResult: ...


class Recorder:
    """The PreToolUse / PostToolUse hooks: enforce the allowlist and the tool-call cap, and record each step."""

    def __init__(self, allowed: set[str], max_calls: int = MAX_TOOL_CALLS):
        self.allowed, self.max_calls = allowed, max_calls
        self.steps: list[dict] = []
        self.seen_urls: set[str] = set()          # links the tools returned: the model may only link to these
        self._open: dict[str, dict] = {}

    @staticmethod
    def _deny(reason: str) -> dict:
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": reason}}

    async def pre(self, inp: dict, tool_use_id: str | None, _ctx: Any) -> dict:
        name, args = inp.get("tool_name", ""), inp.get("tool_input") or {}
        step = {"tool": _short_tool(name), "input": args, "start": time.time(), "end": None, "status": "ok"}
        self.steps.append(step)
        used = sum(1 for s in self.steps if s["status"] != "denied")
        if name not in self.allowed:
            step.update(status="denied", end=time.time(), error="not an allowed tool (read-only assistant)")
            return self._deny(f"{name} is not available: this assistant is read-only and uses the ci tools only")
        if used > self.max_calls:
            step.update(status="denied", end=time.time(), error=f"over the limit of {self.max_calls} tool calls")
            return self._deny(f"the limit of {self.max_calls} tool calls is used up: answer now with what you have")
        self._open[tool_use_id or inp.get("tool_use_id") or str(len(self.steps))] = step
        return {}

    async def post(self, inp: dict, tool_use_id: str | None, _ctx: Any) -> dict:
        step = self._open.pop(tool_use_id or inp.get("tool_use_id") or "", None) or next(
            (s for s in reversed(self.steps) if s["end"] is None), None)
        resp = inp.get("tool_response")
        text = resp if isinstance(resp, str) else repr(resp)
        self.seen_urls.update(u.rstrip(".,;") for u in URL_IN_TEXT_RE.findall(text))
        if step is not None:
            step["end"] = time.time()
            step["result_chars"] = len(text)
            if isinstance(resp, dict) and resp.get("isError") or inp.get("hook_event_name") == "PostToolUseFailure":
                step.update(status="error", error=text[:300])
        return {}


def _short_tool(name: str) -> str:
    return name.split("__", 2)[-1] if name.startswith("mcp__") else name


class SdkAssistantRunner:
    """Runs one question as a Claude Agent SDK session with no built-in tools and no personal settings."""

    def run(self, cfg: AgentConfig) -> AgentResult:
        return asyncio.run(asyncio.wait_for(self._run(cfg), TIMEOUT_S))

    @staticmethod
    def build_options(cfg: AgentConfig):
        from claude_agent_sdk import ClaudeAgentOptions, HookMatcher
        return ClaudeAgentOptions(
            system_prompt=cfg.system_prompt, model=cfg.model, cwd=str(PROJECT_ROOT),
            setting_sources=[],                       # none of ~/.claude or the project's settings, skills or MCPs
            tools=[],                                 # no Bash/Read/Edit/Write/Web/Task
            mcp_servers=cfg.mcp_servers, strict_mcp_config=True,
            allowed_tools=cfg.allowed_tools,
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[cfg.recorder.pre])],
                   "PostToolUse": [HookMatcher(matcher=None, hooks=[cfg.recorder.post])]},
            max_turns=cfg.max_turns, max_budget_usd=cfg.max_budget_usd,
            permission_mode="default", env=dict(cfg.env or {}))

    async def _run(self, cfg: AgentConfig) -> AgentResult:
        from claude_agent_sdk import ClaudeSDKClient, ResultMessage
        os.environ.pop("ANTHROPIC_API_KEY", None)        # the user's Claude Code login, never an API key
        result = AgentResult(False, "")
        async with ClaudeSDKClient(options=self.build_options(cfg)) as client:
            await client.query(cfg.prompt)
            async for m in client.receive_response():
                if isinstance(m, ResultMessage):
                    result = AgentResult(ok=not m.is_error, text=m.result or "", cost_usd=float(m.total_cost_usd or 0),
                                         session_id=m.session_id, subtype=m.subtype or "")
        return result


_runner: AssistantRunner | None = None            # tests install a scripted one


def runner() -> AssistantRunner:
    return _runner or SdkAssistantRunner()


# ── wiring: MCP servers, budget ───────────────────────────────────────
def mcp_servers(session: str, user: str) -> tuple[dict, list[str]]:
    env = {"PYTHONPATH": str(PROJECT_ROOT), "CI_URL": os.environ.get("CI_SELF_URL", "http://127.0.0.1:8790"),
           "CI_MCP_SESSION": session, "CI_MCP_USER": user, "CI_MCP_TRACE_ENV": TRACE_ENV}
    for k in ("CI_SERVICE_TOKEN", "CI_MCP_TRACE", "CI_LANGFUSE", "HOME", "PATH"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    servers = {"ci": {"type": "stdio", "command": sys.executable, "args": ["-m", "changeintel", "mcp"], "env": env}}
    return servers, [f"mcp__ci__{t}" for t in CI_TOOLS]


# ── citations → links ─────────────────────────────────────────────────
def resolve(ctx, ref: str) -> dict | None:
    """{ref, title, url, source} for a ref the answer cites, or None if it does not point at anything real."""
    idx = getattr(getattr(ctx, "semantic", None), "index", None)
    d = idx.get(ref) if idx is not None else None
    if d is not None:                                    # url None: real, but without a page of its own
        return {"ref": ref, "title": d.title, "url": d.url, "source": d.source}
    kind, _, rest = ref.partition(":")
    if kind == "code":
        n = ctx.store.load_graph().nodes.get(rest)
        if n is not None and n.file:
            return {"ref": ref, "title": n.name, "url": ctx.blob(n.file, n.line_start), "source": "code"}
    elif kind == "run":
        r = ctx.store.get_run(rest)
        if r:
            return {"ref": ref, "title": f"#{r['ticket_id']} {r.get('title') or ''}".strip(),
                    "url": f"/change-intel?run={rest}", "source": "run"}
    elif kind == "catalog":
        m = re.fullmatch(r"([a-z]+):([a-z0-9._-]+)/([A-Za-z0-9._-]+)", rest)
        if m:                                            # from the Backstage tools; the catalog page 404s if wrong
            k, ns, name = m.groups()
            return {"ref": ref, "title": name, "url": f"/catalog/{ns}/{k}/{name}", "source": "catalog"}
    return None


def link_citations(ctx, text: str, known_urls: set[str]) -> tuple[str, list[dict]]:
    """Turn each [[ref]] into a numbered marker linked to its source ("[1]", same number as the source list), and any
    link or URL nobody gave the model into plain text. A ref with no page of its own (an event, a config value) or one
    that points at nothing loses its marker; a label given as [[ref|label]] stays as plain text."""
    cites: dict[str, dict] = {}

    def cite(m: re.Match) -> str:
        ref, label = m.group(1).strip(), (m.group(2) or "").strip()
        c = cites.get(ref) or resolve(ctx, ref)
        if c is None or not c.get("url"):
            return label
        if ref not in cites:
            cites[ref] = {**c, "n": len(cites) + 1}
        marker = f"[[{cites[ref]['n']}]]({cites[ref]['url']})"
        return f"{label} {marker}" if label else marker

    out = CITE_RE.sub(cite, text)
    out = re.sub(r"[ \t]+([.,;:])", r"\1", re.sub(r"[ \t]{2,}", " ", out))   # left by dropped markers
    allowed = known_urls | {c["url"] for c in cites.values()}
    out = LINK_RE.sub(lambda m: m.group(0) if m.group(2) in allowed else m.group(1), out)
    out = BARE_URL_RE.sub(lambda m: m.group(0) if m.group(0) in allowed else f"`{m.group(0)}`", out)
    return out, list(cites.values())


def _md(s: str) -> str:
    return s.replace("[", "(").replace("]", ")")


# ── the question ──────────────────────────────────────────────────────
def build_prompt(question: str, history: list[dict], hits: list[dict], note: str | None) -> str:
    parts = []
    turns = [h for h in history if h.get("role") in ("user", "assistant") and h.get("content")]
    if turns:
        parts.append("Conversation so far:\n" + "\n\n".join(
            f"{'User' if h['role'] == 'user' else 'Assistant'}: {str(h['content'])[:1500]}" for h in turns[-8:]))
    parts.append(f"Question: {question}")
    if hits:
        parts.append("Semantic search results for the question (best first; cite with the ref):\n" + "\n".join(
            f"- [[{h['ref']}]] {h['source']}/{h['kind']}: {h['title']} (score {h['score']})\n  {h['snippet'][:280]}"
            for h in hits))
    else:
        parts.append(f"Semantic search found nothing{f' ({note})' if note else ''}; use the tools.")
    return "\n\n".join(parts)


def ask(ctx, question: str, history: list[dict] | None = None, user: str = "unknown",
        conversation: str | None = None) -> dict:
    from . import llm_gateway
    start, qid = time.time(), uuid.uuid4().hex[:10]
    session = f"assistant-{conversation or qid}"[:80]
    sem = getattr(ctx, "semantic", None)
    note, hits = None, []
    if sem is None or not sem.index.docs:
        note = "the semantic index is not built yet"
    else:
        hits = sem.index.search(question, k=PRE_SEARCH_K)

    if llm_gateway.enabled() and ctx.gateway is None:
        raise AssistantError(getattr(ctx, "gateway_error", None) or "the LiteLLM gateway is not available")
    gw, secret, env, model, budget = ctx.gateway, None, {}, DIRECT_MODEL, DIRECT_BUDGET_USD
    if gw is not None:
        try:
            secret = gw.question_key(qid, user)
        except llm_gateway.GatewayError as e:
            raise AssistantError(str(e)) from e
        env, model, budget = gw.key_env(secret, MODEL), MODEL, None

    servers, allowed = mcp_servers(session, user)
    rec = Recorder(set(allowed))
    cfg = AgentConfig(SYSTEM_PROMPT, build_prompt(question, history or [], hits, note), model, servers, allowed, rec,
                      max_budget_usd=budget, env=env)
    error = None
    try:
        res = runner().run(cfg)
    except (asyncio.TimeoutError, TimeoutError):
        res, error = AgentResult(False, ""), f"no answer within {int(TIMEOUT_S)} s"
    except Exception as e:                                   # the CLI failed to start, LiteLLM refused, ...
        log.warning("assistant session failed: %s", e)
        res, error = AgentResult(False, ""), f"{type(e).__name__}: {str(e)[:300]}"
    finally:
        spend = None
        if secret:
            try:
                gw.block(secret)
                spend = gw.key_spend(secret)        # what LiteLLM counted; Claude Code cannot price its model names
            except llm_gateway.GatewayError as e:
                log.warning("could not block the question key: %s", e)

    text = res.text
    limited = llm_gateway.budget_exceeded(text) or _usage_limited(text)
    if limited:
        error, text = limited, ""
    if not res.ok and not error:
        error = f"the assistant stopped early ({res.subtype or 'error'})"
    known = {h["url"] for h in hits if h.get("url")} | rec.seen_urls
    answer, citations = link_citations(ctx, text, known)
    steps = [{"tool": s["tool"], "input": s["input"], "status": s["status"],
              "ms": round(((s["end"] or time.time()) - s["start"]) * 1000), **({"error": s["error"]} if s.get("error") else {})}
             for s in rec.steps]
    out = {"id": qid, "session": session, "answer": answer, "citations": citations, "steps": steps,
           "search": [{k: h.get(k) for k in ("ref", "source", "kind", "title", "url", "score")} for h in hits],
           "model": model, "cost_usd": round(spend if spend else res.cost_usd, 6),
           "cost_source": "litellm" if spend else "claude-code-estimate", "seconds": round(time.time() - start, 1),
           "error": error, "budget_exceeded": bool(llm_gateway.budget_exceeded(res.text))}
    _trace(out, question, user, start, rec.steps, history or [])
    return out


def _usage_limited(text: str) -> str | None:
    from .agentic.runner import usage_limited
    return usage_limited(text)


# ── Langfuse ──────────────────────────────────────────────────────────
_send: Callable[[list], None] | None = None       # tests install a list.append


def _trace(out: dict, question: str, user: str, start: float, steps: list[dict], history: list[dict]) -> None:
    try:
        trace_id, root, end = uuid.uuid4().hex, uuid.uuid4().hex[:16], time.time()
        common = {"session": out["session"], "user": user, "environment": TRACE_ENV}
        meta = {"source": "ai-assistant", "model": out["model"], "tool_calls": len(steps), "cost_usd": out["cost_usd"],
                "citations": [c["ref"] for c in out["citations"]], "search_hits": [h["ref"] for h in out["search"]],
                "follow_up": bool(history)}
        obs = [tracing.Obs(id=root, trace_id=trace_id, parent=None, name="ask", type="agent", start=start, end=end,
                           input={"question": question}, output=out["answer"] or {"error": out["error"]}, metadata=meta,
                           level="ERROR" if out["error"] else None, status=(out["error"] or "")[:300] or None,
                           trace={"name": "assistant · ask", "tags": ["ai-assistant"], "input": {"question": question},
                                  "output": out["answer"] or {"error": out["error"]}, "metadata": meta}, **common)]
        for s in steps:
            obs.append(tracing.Obs(id=uuid.uuid4().hex[:16], trace_id=trace_id, parent=root, name=s["tool"], type="tool",
                                   start=s["start"], end=s["end"] or end, input=s["input"],
                                   metadata={"status": s["status"], "result_chars": s.get("result_chars")},
                                   level="WARNING" if s["status"] != "ok" else None, status=s.get("error"), **common))
        if _send is not None:
            _send(obs)
            return
        cfg = tracing.settings()
        if cfg:
            threading.Thread(target=_send_quietly, args=(obs, cfg), name="assistant-langfuse", daemon=True).start()
    except Exception:
        log.debug("could not trace the question", exc_info=True)


def _send_quietly(obs: list, cfg: dict) -> None:
    try:
        tracing.send(obs, cfg)
    except Exception as e:
        log.warning("Langfuse tracing of an assistant question failed: %s", e)
