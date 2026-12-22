"""LiteLLM gateway: models and per-run budgets decided in LiteLLM, enforced there, costs read back from it.
A fake LiteLLM (httpx.MockTransport) stands in for the proxy; nothing leaves the process."""
from __future__ import annotations

import json
import stat
from types import SimpleNamespace

import httpx
import pytest

from changeintel import llm_gateway
from changeintel.agentic.agents import AgentFileError, analysis_agents, load_agent
from changeintel.implement import Implementation

from .test_pipeline import REQUIREMENTS, happy_script, make_pipeline, _agent_file

MASTER = "sk-master-test"


class FakeLiteLLM:
    """Just enough of LiteLLM's management API, with the same response shapes."""

    def __init__(self):
        self.models = {"ci-coder": "anthropic/claude-haiku-5-5"}        # one exists already (made in the UI)
        self.budgets = {}
        self.teams = []
        self.keys = {}                                                    # secret -> key row
        self.spend_logs = []                                              # rows: api_key secret, session_id, spend
        self.calls = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == f"Bearer {MASTER}"
        path, body = req.url.path, json.loads(req.content or b"{}")
        self.calls.append((req.method, path))
        if path == "/model/info":
            return httpx.Response(200, json={"data": [{"model_name": n, "litellm_params": {"model": m}}
                                                      for n, m in self.models.items()]})
        if path == "/model/new":
            self.models[body["model_name"]] = body["litellm_params"]["model"]
            return httpx.Response(200, json={"model_name": body["model_name"]})
        if path == "/budget/list":
            return httpx.Response(200, json=[{"budget_id": k, "max_budget": v} for k, v in self.budgets.items()])
        if path == "/budget/new":
            self.budgets[body["budget_id"]] = body["max_budget"]
            return httpx.Response(200, json=body)
        if path == "/budget/info":
            return httpx.Response(200, json=[{"budget_id": b, "max_budget": self.budgets[b]} for b in body["budgets"] if b in self.budgets])
        if path == "/team/list":
            return httpx.Response(200, json=self.teams)
        if path == "/team/new":
            t = {"team_id": "team-1", "team_alias": body["team_alias"], "models": body["models"]}
            self.teams.append(t)
            return httpx.Response(200, json=t)
        if path == "/team/update":
            next(t for t in self.teams if t["team_id"] == body["team_id"])["models"] = body["models"]
            return httpx.Response(200, json={})
        if path == "/key/generate":
            secret = f"sk-run-{len(self.keys) + 1}"
            self.keys[secret] = {**body, "token": f"hash{len(self.keys) + 1}", "spend": 0.0, "max_budget": body.get("max_budget"),
                                 "blocked": False}
            return httpx.Response(200, json={"key": secret, "token": self.keys[secret]["token"],
                                             "key_alias": body["key_alias"]})
        if path == "/key/info":
            k = self.keys[req.url.params["key"]]
            k["spend"] = sum(r["spend"] for r in self.spend_logs if r["api_key"] == req.url.params["key"])
            return httpx.Response(200, json={"info": k})
        if path == "/key/block":
            self.keys[body["key"]]["blocked"] = True
            return httpx.Response(200, json={})
        if path == "/spend/logs":
            return httpx.Response(200, json=[r for r in self.spend_logs if r["api_key"] == req.url.params["api_key"]])
        return httpx.Response(404, json={"error": {"message": f"no route {path}"}})


@pytest.fixture()
def gateway(monkeypatch, tmp_path):
    monkeypatch.setenv("CI_LLM_GATEWAY", "on")
    fake = FakeLiteLLM()
    gw = llm_gateway.Gateway(tmp_path, url="http://litellm.test", master_key=MASTER,
                             transport=httpx.MockTransport(fake.handler), log_wait_s=0)
    gw.setup()
    llm_gateway.install(gw)
    return gw, fake


def test_setup_creates_what_is_missing_and_never_changes_what_exists(gateway):
    gw, fake = gateway
    assert fake.models["ci-coder"] == "anthropic/claude-haiku-5-5"
    assert fake.models["ci-code-reviewer"] == "anthropic/claude-sonnet-5-5" and len(fake.models) == 9
    assert fake.budgets == {"ci-ticket-run": 2.60, "ci-assistant-question": 0.25}
    assert set(fake.teams[0]["models"]) == set(llm_gateway.DEFAULT_MODELS)
    fake.models["ci-coder"] = "anthropic/claude-sonnet-5-5"               # someone changed it in the UI
    fake.budgets["ci-ticket-run"] = 5.0
    assert gw.setup() == [] and fake.models["ci-coder"] == "anthropic/claude-sonnet-5-5"
    assert fake.budgets["ci-ticket-run"] == 5.0


def test_agents_use_litellm_model_names_with_the_gateway_on(gateway, monkeypatch):
    assert load_agent("coder").run_model == "ci-coder"
    assert {k: a.model for k, a in analysis_agents().items()} == {
        "validator": "ci-validator", "analyst": "ci-analyst", "architect": "ci-architect", "qa": "ci-qa",
        "reviewer": "ci-reviewer"}
    monkeypatch.setenv("CI_LLM_GATEWAY", "off")
    assert load_agent("coder").run_model == "haiku" and load_agent("code-reviewer").run_model == "sonnet"


def test_agent_file_with_a_litellm_model_needs_a_fallback(tmp_path):
    _agent_file(tmp_path, "analyst", model="ci-analyst")
    with pytest.raises(AgentFileError, match="fallback_model"):
        load_agent("analyst", tmp_path)
    _agent_file(tmp_path, "analyst", model="ci-analyst", fallback_model="haiku")
    assert load_agent("analyst", tmp_path).fallback_model == "haiku"


def test_one_key_per_run_with_the_shared_budget_and_the_secret_kept_out_of_the_run(gateway, tmp_path):
    gw, fake = gateway
    run = {"id": "abc123", "ticket_id": "14"}
    env = gw.session_env(run, "ci-coder")
    secret = gw.run_key(run)
    assert gw.run_key(run) == secret and len(fake.keys) == 1             # reused: Phase 2, repairs, resumes
    key = fake.keys[secret]
    assert key["key_alias"] == "ticket-14 · abc123" and key["budget_id"] == "ci-ticket-run"
    assert key["max_budget"] == 2.60                                     # the key's own limit: the one LiteLLM enforces
    assert key["team_id"] == "team-1" and key["metadata"]["ticket"] == "14"
    assert env == {"ANTHROPIC_BASE_URL": "http://litellm.test",
                   "ANTHROPIC_CUSTOM_HEADERS": f"x-litellm-api-key: Bearer {secret}",
                   "ANTHROPIC_SMALL_FAST_MODEL": "ci-coder", "ANTHROPIC_DEFAULT_HAIKU_MODEL": "ci-coder"}
    assert secret not in json.dumps(run) and run["llm_gateway"]["token"] == "hash1"
    keys_file = tmp_path / llm_gateway.KEYS_FILE
    assert stat.S_IMODE(keys_file.stat().st_mode) == 0o600
    fake.spend_logs.append({"api_key": secret, "session_id": "s1", "spend": 0.75})
    assert gw.budget(run) == {"key_alias": "ticket-14 · abc123", "spend": 0.75, "max_budget": 2.60,
                              "remaining": 1.85, "blocked": False, "budget_id": "ci-ticket-run"}
    gw.close(run)
    assert fake.keys[secret]["blocked"] and run["llm_gateway"]["closed_at"]


def test_analysis_runs_through_litellm_and_costs_come_from_its_spend_logs(gateway, indexed, tmp_path):
    gw, fake = gateway
    store, ix, repo, _ = indexed

    def script(spec, call):
        text, _ = happy_script(spec, call)
        secret = next(iter(fake.keys))
        fake.spend_logs += [{"api_key": secret, "session_id": "scripted-analysis-1", "spend": 0.30},
                            {"api_key": secret, "session_id": "scripted-analysis-1", "spend": 0.07}]
        return text, 0.42                                     # Claude Code's own (wrong) figure

    p = make_pipeline(store, repo, tmp_path, {"analysis": script})
    run = p.start(7, background=False)
    assert run["state"] == "awaiting_approval", run.get("error")
    spec = p.runner.specs[0]
    assert spec.model == "ci-orchestrator" and spec.max_budget_usd is None
    assert spec.env["ANTHROPIC_BASE_URL"] == "http://litellm.test"
    assert run["llm_cost_usd"] == 0.37 and run["llm_sessions"][0]["cost_source"] == "litellm"
    assert run["agent_config"]["resolved"]["ci-orchestrator"] == "anthropic/claude-haiku-5-5"
    started = next(e for e in store.events(run["id"]) if "BMAD team started" in e["message"])
    assert "LiteLLM key ticket-7 · " in started["message"] and "budget $2.60" in started["message"]
    p.decide(run["id"], "analysis", "rejected", "user:default/dev", "no")
    assert next(iter(fake.keys.values()))["blocked"]


def test_budget_refusal_pauses_the_run_and_resume_continues_after_it_is_raised(gateway, indexed, tmp_path):
    gw, fake = gateway
    store, ix, repo, _ = indexed

    def over_budget(spec, call):
        if spec.resume is None:
            call("validate_ticket", {"verdict": "clear", "questions": [], "assumptions": []})
            call("record_requirements", REQUIREMENTS)
            return ("API Error: 422 Budget has been exceeded! Key=ticket-7 (sk-...abcd) Current cost: 2.61, "
                    "Max budget: 2.6"), 0.0
        return happy_script(spec, call)

    p = make_pipeline(store, repo, tmp_path, {"analysis": over_budget})
    run = p.start(7, background=False)
    assert run["state"] == "paused_limit" and run["limit_kind"] == "budget"
    assert "LiteLLM → Virtual Keys → ticket-7 · " in run["limit_message"]
    assert run["requirements"]["summary"] == "pause"            # work so far is kept
    done = p.resume(run["id"], "user:default/dev", background=False)
    assert done["state"] == "awaiting_approval" and p.runner.specs[1].resume == "scripted-analysis-1"
    assert len(fake.keys) == 1                                  # the same key (and its raised limit)
    assert any("after the LiteLLM budget was raised" in e["message"] for e in store.events(run["id"]))


def test_phase2_asks_litellm_whether_budget_is_left(gateway):
    gw, fake = gateway
    run = {"id": "r2", "ticket_id": "15", "implementation": {"cost_usd": 99}}
    me = SimpleNamespace(_gateway=lambda: gw)
    assert Implementation._budget_used_up(me, run, 0.3) is None     # the engine's own sums no longer decide
    secret = gw.run_key(run)
    fake.spend_logs.append({"api_key": secret, "session_id": "s", "spend": 2.60})
    why = Implementation._budget_used_up(me, run, 0.3)
    assert "LiteLLM budget ($2.60) is used up" in why and "Virtual Keys → ticket-15 · r2" in why


def test_refusal_text_is_recognised():
    assert llm_gateway.budget_exceeded("API Error: 422 Budget has been exceeded! Key=x Current cost: 1")
    assert not llm_gateway.budget_exceeded("Implemented step 2; the budget field is now validated.")
    assert not llm_gateway.budget_exceeded(None)


def test_unreachable_litellm_gives_a_clear_error(tmp_path):
    def down(req):
        raise httpx.ConnectError("refused")
    gw = llm_gateway.Gateway(tmp_path, url="http://litellm.test", master_key=MASTER, transport=httpx.MockTransport(down))
    with pytest.raises(llm_gateway.GatewayError, match="not reachable.*CI_LLM_GATEWAY=off"):
        gw.run_key({"id": "x", "ticket_id": "1"})


def test_the_key_limit_follows_the_budget_amount_at_the_time_and_is_never_missing(gateway):
    gw, fake = gateway
    fake.budgets["ci-ticket-run"] = 5.0                                   # raised in the UI: new runs get it
    assert fake.keys[gw.run_key({"id": "r5", "ticket_id": "1"})]["max_budget"] == 5.0
    del fake.budgets["ci-ticket-run"]
    with pytest.raises(llm_gateway.GatewayError, match="budget 'ci-ticket-run' is missing"):
        gw.run_key({"id": "r6", "ticket_id": "1"})                        # never a key without a limit


# ── a budget chosen when the run is started (Backstage dropdown) ──────
def test_a_run_started_with_a_budget_gets_that_limit_on_its_key(gateway):
    gw, fake = gateway
    run = {"id": "r7", "ticket_id": "1", "budget_usd": 5.0}
    assert fake.keys[gw.run_key(run)]["max_budget"] == 5.0 and run["llm_gateway"]["max_budget"] == 5.0
    plain = {"id": "r8", "ticket_id": "1"}
    assert fake.keys[gw.run_key(plain)]["max_budget"] == 2.60                # no choice: the budget's amount


def test_budget_choices_are_presets_plus_the_default_up_to_the_maximum(monkeypatch):
    assert llm_gateway.budget_choices(2.6) == [1.0, 2.6, 5.0, 10.0]
    assert llm_gateway.budget_choices(5.0) == [1.0, 5.0, 10.0]
    monkeypatch.setattr(llm_gateway, "MAX_RUN_BUDGET_USD", 4.0)
    assert llm_gateway.budget_choices(2.6) == [1.0, 2.6] and llm_gateway.budget_choices(None) == [1.0]


def test_api_takes_a_budget_when_starting_a_run_and_checks_it(gateway, indexed, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from changeintel.api import Context, Settings, create_app
    from changeintel.azure import FixtureBoards
    gw, _ = gateway
    store, ix, repo, _ = indexed
    (tmp_path / "items.json").write_text("[]")
    monkeypatch.setenv("CI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CI_REPO_URL", "https://github.com/example/mini-engine")
    monkeypatch.setenv("CI_SERVICE_TOKEN", "s3cret")
    ctx = Context(Settings(), boards=FixtureBoards(tmp_path / "items.json"))
    ctx.store, ctx.indexer, ctx.gateway = store, ix, gw
    started = []
    ctx.pipeline.start = lambda tid, fresh=False, budget_usd=None: started.append((tid, budget_usd)) or {"id": "x"}
    client = TestClient(create_app(ctx))
    h = {"x-ci-token": "s3cret"}
    assert client.post("/tickets/7/runs?budget_usd=5", headers=h).status_code == 200
    assert client.post("/tickets/7/runs", headers=h).status_code == 200
    assert started == [(7, 5.0), (7, None)]
    for bad in ("0", "-1", "10.01", "abc"):
        assert client.post(f"/tickets/7/runs?budget_usd={bad}", headers=h).status_code in (400, 422), bad
    assert len(started) == 2                                                    # none of those started a run
    g = client.get("/llm-gateway", headers=h).json()
    assert g["per_run_budget_usd"] == 2.60 and g["budget_choices"] == [1.0, 2.6, 5.0, 10.0] and g["max_run_budget_usd"] == 10.0
    ctx.gateway = None                                                          # gateway off: no per-run budget
    assert client.post("/tickets/7/runs?budget_usd=5", headers=h).status_code == 409


def test_pipeline_keeps_the_chosen_budget_on_the_run(indexed, tmp_path):
    from tests.test_pipeline import make_pipeline
    store, _, repo, _ = indexed
    p = make_pipeline(store, repo, tmp_path)
    p._run = lambda run: None                                                   # only the start, no analysis
    assert p.start(7, background=False, budget_usd=4.999)["budget_usd"] == 5.0
    assert "budget_usd" not in p.start(7, background=False)
