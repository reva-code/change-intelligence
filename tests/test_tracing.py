"""Transcripts -> per-ticket traces and costs; the Langfuse export (with a fake Langfuse)."""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import httpx

from changeintel import tracing as TR
from changeintel import transcripts as T
from changeintel.store import Store

SID = "11111111-2222-3333-4444-555555555555"


def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int((t % 1) * 1000):03d}Z"


def write_transcript(d, t0: float):
    """Orchestrator: prompt -> turn 1 (Task: validator) -> turn 2 (finish). Validator: 1 turn calling get_ticket.
    Two cost-state lines from one process (cumulative) and one from a resumed process carrying the cost on."""
    main = [
        {"type": "user", "timestamp": iso(t0), "message": {"role": "user", "content": "Run the BMAD analysis for Azure DevOps work item #7: Pause"}},
        {"type": "assistant", "timestamp": iso(t0 + 1), "message": {"id": "m1", "model": "claude-haiku-5-5", "content": [
            {"type": "text", "text": "Delegating"}], "usage": {"input_tokens": 100, "output_tokens": 10}}},
        {"type": "assistant", "timestamp": iso(t0 + 2), "message": {"id": "m1", "model": "claude-haiku-5-5", "content": [
            {"type": "tool_use", "id": "toolu_task", "name": "Agent", "input": {"subagent_type": "validator"}}],
            "usage": {"input_tokens": 100, "output_tokens": 20}}},
        {"type": "user", "timestamp": iso(t0 + 9), "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_task", "content": [{"type": "text", "text": "validated: clear"}]}]}},
        {"type": "assistant", "timestamp": iso(t0 + 10), "message": {"id": "m2", "model": "claude-haiku-5-5", "content": [
            {"type": "tool_use", "id": "toolu_fin", "name": "mcp__ci__finish_analysis", "input": {"token": "ghp_" + "a" * 30}}],
            "usage": {"input_tokens": 50, "output_tokens": 30, "cache_read_input_tokens": 1000}}},
        {"type": "user", "timestamp": iso(t0 + 11), "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_fin", "content": "finished", "is_error": False}]}},
        {"type": "cost-state", "startTime": 1, "totalCostUSD": 0.01, "modelUsage": {"claude-haiku-5-5": {"costUSD": 0.01}}},
        {"type": "cost-state", "startTime": 1, "totalCostUSD": 0.03, "modelUsage": {"claude-haiku-5-5": {"costUSD": 0.025},
                                                                                     "claude-sonnet-5-5": {"costUSD": 0.005}}},
    ]
    sub = [
        {"type": "user", "timestamp": iso(t0 + 3), "isSidechain": True, "message": {"role": "user", "content": "Validate work item 7"}},
        {"type": "assistant", "timestamp": iso(t0 + 4), "isSidechain": True, "message": {"id": "s1", "model": "claude-haiku-5-5", "content": [
            {"type": "tool_use", "id": "toolu_get", "name": "mcp__ci__get_ticket", "input": {}}], "usage": {"input_tokens": 200, "output_tokens": 40}}},
        {"type": "user", "timestamp": iso(t0 + 5), "isSidechain": True, "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_get", "content": "#7 Pause a subscription"}]}},
    ]
    (d / f"{SID}.jsonl").write_text("\n".join(json.dumps(x) for x in main) + "\n")
    sd = d / SID / "subagents"
    sd.mkdir(parents=True)
    (sd / "agent-x.jsonl").write_text("\n".join(json.dumps(x) for x in sub) + "\n")
    (sd / "agent-x.meta.json").write_text(json.dumps({"agentType": "validator", "toolUseId": "toolu_task",
                                                      "description": "Validate work item 7", "model": "claude-haiku-5-5"}))


def test_transcript_tree_and_costs_add_up(tmp_path):
    t0 = time.time() - 100
    write_transcript(tmp_path, t0)
    s = T.load_session(SID, directory=tmp_path)
    assert s.exact_cost and abs(s.cost_usd - 0.03) < 1e-9                    # last cumulative line, not the sum
    names = [a.name for a in s.main.agents()]
    assert names == ["main", "validator"]
    turns = list(s.main.turns())
    assert [t.id for t in turns] == ["m1", "s1", "m2"]                        # m1 written as 2 lines = 1 turn
    assert abs(sum(t.cost_usd for t in turns) - 0.025) < 1e-9                 # haiku cost shared over haiku turns
    task = next(it for it in s.main.items if isinstance(it, T.ToolCall) and it.name == "Agent")
    assert task.subagent.name == "validator" and task.output == "validated: clear"
    assert task.subagent.items[1].output == "#7 Pause a subscription"


def make_run(store: Store, t0: float, sessions=True) -> dict:
    run = {"id": "r1", "ticket_id": "7", "title": "Pause", "state": "awaiting_approval", "stage": "risk",
           "created_at": t0 - 1, "ticket": {"id": 7, "title": "Pause", "description": "d"},
           "artifacts": {"ticket": {"content": "# Work item #7: Pause"}}}
    if sessions:
        run["llm_sessions"] = [{"session_id": SID, "phase": "analysis", "agent": "orchestrator", "cost_usd": 0.03}]
    store.save_run(run)
    store.add_event("r1", "ticket", "ticket", "Work item #7 received: Pause", {})
    store.add_event("r1", "requirements", "answer", "user:default/po answered 1 question(s)", {"answers": {"Q1": "rolling"}})
    store.add_event("r1", "plan", "llm", "Plan generated: 3 steps", {"meta": {"model": "sonnet", "cost_usd": 0.2, "duration_s": 5}})
    store.add_event("r1", "approval", "approval", "analysis approved by user:default/lead", {"actor": "user:default/lead"})
    store.add_event("r1", "branch", "phase2", "Implementation started by user:default/lead", {"actor": "user:default/lead"})
    return run


def test_build_run_groups_by_ticket_with_costs_steps_and_humans(tmp_path):
    t0 = time.time() - 100
    write_transcript(tmp_path, t0)
    store = Store(tmp_path / "db.sqlite")
    make_run(store, t0)
    b = TR.build_run(store, "r1", TR.load_runs(store), directory=tmp_path)
    obs = b["_observations"]
    assert {o["session"] for o in obs} == {"ticket-7"}
    roots = [o for o in obs if o.get("trace")]
    # one trace per agent session and one per pre-transcript CLI call, named by ticket number and run number
    assert {o["trace"]["name"] for o in roots} == {"#7 · run 1 · orchestrator", "#7 · run 1 · plan (claude CLI)"}
    assert all(o["parent"] is None for o in roots) and len({o["trace_id"] for o in roots}) == 2
    assert all(o["trace"]["metadata"]["run_no"] == 1 and "run 1" in o["trace"]["tags"] for o in roots)
    assert not any(o["type"] == "event" for o in obs)                           # no run timeline trace
    by_trace = {o["trace_id"]: o["trace"]["name"] for o in roots}
    assert all(o.get("trace_name") == by_trace[o["trace_id"]] for o in obs if not o.get("trace"))  # every step named
    assert {o["trace_id"] for o in obs} == {o["trace_id"] for o in roots}         # every observation is in one of them
    assert all(o["trace"]["user"] == "user:default/po" for o in roots)        # the first human who acted
    orch = next(o for o in roots if o["name"] == "orchestrator")
    assert "agent:orchestrator" in orch["trace"]["tags"] and "status:completed" in orch["trace"]["tags"]
    assert "cost_usd" not in orch["trace"]["metadata"]                          # Langfuse adds the costs up, not us
    # transcript turns + the old CLI call (no transcript) + Claude Code's unattributed sonnet cost
    assert abs(b["total_usd"] - (0.03 + 0.2)) < 1e-6
    gens = [o for o in obs if o["type"] == "generation"]
    assert abs(sum(o["cost"]["total"] for o in gens) - 0.23) < 1e-6
    assert any(o["name"] == "plan (claude CLI)" for o in gens)
    assert any(o["name"] == "Claude Code internal" for o in gens)
    assert {o["name"] for o in gens if o.get("usage")} == {"orchestrator", "validator"}   # named by agent: Langfuse groups by name
    sub = next(o for o in obs if o["type"] == "agent" and o["name"].startswith("validator"))
    assert any(o["parent"] == sub["id"] and o["name"] == "get_ticket" for o in obs)
    agents = {(a["phase"], a["agent"]): a for a in b["agents"]}
    assert agents[("analysis", "validator")]["turns"] == 1 and agents[("analysis", "orchestrator")]["tool_calls"] == 2
    kinds = [s["kind"] for s in b["steps"]]
    assert "human" in kinds and "agent" in kinds and "engine" in kinds        # still in the engine's own summary
    assert [s["start"] for s in b["steps"]] == sorted(s["start"] for s in b["steps"])
    ids = [o["id"] for o in obs]
    assert len(ids) == len(set(ids))
    parents = {o["parent"] for o in obs if o.get("parent")}
    assert parents <= set(ids)                                                 # no dangling parent
    # stable: building again gives the same ids (so re-sending updates instead of duplicating)
    assert ids == [o["id"] for o in TR.build_run(store, "r1", TR.load_runs(store), directory=tmp_path)["_observations"]]


def test_failed_and_paused_sessions_are_marked(tmp_path):
    t0 = time.time() - 100
    write_transcript(tmp_path, t0)
    store = Store(tmp_path / "db.sqlite")
    run = make_run(store, t0)
    for state, want, level in (("failed", "failed", "ERROR"), ("paused_limit", "paused", "WARNING")):
        run["state"] = state
        run["limit_message"] = "You've hit your limit · resets 4:50pm"
        store.save_run(run)
        b = TR.build_run(store, "r1", TR.load_runs(store), directory=tmp_path)
        orch = next(t for t in b["traces"] if t["agent"] == "orchestrator")
        assert orch["status"] == want
        root = next(o for o in b["_observations"] if o.get("trace") and o["name"] == "orchestrator")
        assert root["level"] == level and f"status:{want}" in root["trace"]["tags"]


def test_unrecorded_sessions_are_matched_and_manual_ones_ignored(tmp_path):
    t0 = time.time() - 100
    write_transcript(tmp_path, t0)
    (tmp_path / "99999999-0000-0000-0000-000000000000.jsonl").write_text(json.dumps(
        {"type": "user", "timestamp": iso(t0 + 2), "message": {"role": "user", "content": "Reply with the single word OK."}}) + "\n")
    store = Store(tmp_path / "db.sqlite")
    make_run(store, t0, sessions=False)
    got = TR.run_sessions(store.get_run("r1"), TR.load_runs(store), tmp_path)
    assert [s["session_id"] for s in got] == [SID] and got[0]["agent"] == "orchestrator"


def test_record_session_uses_transcript_cost_and_returns_the_increment(tmp_path, monkeypatch):
    monkeypatch.setenv("CI_TRANSCRIPTS_DIR", str(tmp_path))
    run: dict = {}
    res = SimpleNamespace(session_id="no-transcript", cost_usd=0.1, turns=3, subtype="success")
    assert TR.record_session(run, res, "analysis", "orchestrator", "haiku", 0) == (0.1, 0.1)
    assert TR.record_session(run, SimpleNamespace(**{**res.__dict__, "cost_usd": 0.05}), "analysis", "orchestrator",
                             "haiku", 0, resumed=True) == (0.15, 0.05)
    write_transcript(tmp_path, time.time() - 50)
    res2 = SimpleNamespace(session_id=SID, cost_usd=0.03, turns=2, subtype="success")
    TR.record_session(run, res2, "analysis", "orchestrator", "haiku", 0)
    # resumed: the SDK reports the cumulative 0.03 again; the transcript keeps it at 0.03, increment 0
    assert TR.record_session(run, res2, "analysis", "orchestrator", "haiku", 0, resumed=True) == (0.03, 0.0)
    assert TR.phase_cost(run, "analysis") == round(0.15 + 0.03, 4)


def test_otel_export_masks_secrets_and_sets_langfuse_attributes(tmp_path):
    t0 = time.time() - 100
    write_transcript(tmp_path, t0)
    store = Store(tmp_path / "db.sqlite")
    make_run(store, t0)
    obs = TR.build_run(store, "r1", TR.load_runs(store), directory=tmp_path)["_observations"]
    bodies = []

    def handler(request: httpx.Request):
        assert request.url.path == "/api/public/otel/v1/traces"
        assert request.headers["authorization"].startswith("Basic ")
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={})

    cfg = {"host": "http://lf.test", "public_key": "pk", "secret_key": "sk", "project_id": "p"}
    n = TR.send(obs, cfg, client=httpx.Client(transport=httpx.MockTransport(handler)), batch=10)
    assert n == len(obs) and len(bodies) == -(-len(obs) // 10)
    spans = [s for b in bodies for s in b["resourceSpans"][0]["scopeSpans"][0]["spans"]]
    text = json.dumps(spans, ensure_ascii=False)
    assert "ghp_" + "a" * 30 not in text and "ghp_…[masked]" in text
    attrs = lambda s: {a["key"]: a["value"] for a in s["attributes"]}  # noqa: E731
    gen = next(s for s in spans if attrs(s).get("langfuse.observation.type", {}).get("stringValue") == "generation"
               and "langfuse.observation.usage_details" in attrs(s))
    a = attrs(gen)
    assert a["langfuse.session.id"]["stringValue"] == "ticket-7"
    assert json.loads(a["langfuse.observation.cost_details"]["stringValue"])["total"] > 0
    root = next(s for s in spans if "langfuse.trace.name" in attrs(s))
    assert "parentSpanId" not in root and attrs(root)["langfuse.trace.tags"]["arrayValue"]["values"][0]["stringValue"] == "ticket-7"


def test_only_new_or_changed_observations_are_sent_again(tmp_path):
    t0 = time.time() - 100
    write_transcript(tmp_path, t0)
    store = Store(tmp_path / "db.sqlite")
    make_run(store, t0)
    calls = []
    client = httpx.Client(transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(200, json={})))
    cfg = {"host": "http://lf.test", "public_key": "pk", "secret_key": "sk"}
    log = TR.SentLog(store)
    obs = TR.build_run(store, "r1", TR.load_runs(store), directory=tmp_path)["_observations"]
    assert TR.send(obs, cfg, client=client, sent_log=log) == len(obs)
    assert TR.send(obs, cfg, client=client, sent_log=log) == 0              # nothing changed: nothing sent
    store.add_event("r1", "branch", "tests", "Baseline: 12 passed", {})
    obs2 = TR.build_run(store, "r1", TR.load_runs(store), directory=tmp_path)["_observations"]
    assert TR.send(obs2, cfg, client=client, sent_log=log) == 0             # timeline events are not traced
    run = store.get_run("r1")
    run["state"] = "failed"
    store.save_run(run)
    obs3 = TR.build_run(store, "r1", TR.load_runs(store), directory=tmp_path)["_observations"]
    assert TR.send(obs3, cfg, client=client, sent_log=log) == 2              # the two trace roots (new status)


def test_store_listeners_never_break_events(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    seen = []
    store.listeners += [lambda rid: seen.append(rid), lambda rid: 1 / 0]
    store.add_event("r9", "ticket", "ticket", "x", {})
    assert seen == ["r9"]


def test_tracing_is_off_in_tests():
    assert TR.settings() is None


def test_langfuse_reader_reshapes_langfuse_totals_without_adding(monkeypatch):
    """The reader only asks Langfuse; the totals it returns are Langfuse's own numbers."""
    from changeintel import langfuse_read as LR
    monkeypatch.setattr(LR, "settings", lambda: {"host": "http://lf", "public_key": "p", "secret_key": "s", "project_id": "P"})
    LR._cache.clear()
    asked = []

    def fake_get(path, params):
        asked.append(path)
        if path.endswith("/metrics"):
            q = json.loads(params["query"])
            dims = [d["field"] for d in q["dimensions"]]
            if dims == [] and q["filters"][0]["operator"] == "any of":
                return {"data": [{"sum_totalCost": 0.25, "sum_totalTokens": 200}]}
            if dims == []:
                return {"data": [{"sum_totalCost": 1.5, "sum_totalTokens": 900, "uniq_traceId": 2}]}
            if dims == ["traceId"]:
                return {"data": [{"traceId": "a" * 32, "sum_totalCost": 1.25, "sum_totalTokens": 700, "count_count": 9},
                                 {"traceId": "b" * 32, "sum_totalCost": 0.25, "sum_totalTokens": 200, "count_count": 3}]}
            if dims == ["traceId", "type"]:
                return {"data": [{"traceId": "a" * 32, "type": "GENERATION", "count_count": 4},
                                 {"traceId": "a" * 32, "type": "TOOL", "count_count": 3}]}
            return {"data": [{"providedModelName": "claude-haiku-5-5", "sum_totalCost": 1.5}]}
        return {"data": [
            {"id": "r1", "traceId": "a" * 32, "type": "AGENT", "name": "orchestrator", "startTime": "2026-11-30T06:00:00Z",
             "endTime": "2026-11-30T06:01:00Z", "metadata": {"status": "running", "run_id": "x1", "agent": "orchestrator"}},
            {"id": "r1", "traceId": "a" * 32, "type": "AGENT", "name": "orchestrator", "startTime": "2026-11-30T06:00:00Z",
             "endTime": "2026-11-30T06:02:00Z", "metadata": {"status": "failed", "run_id": "x1", "agent": "orchestrator"},
             "statusMessage": "the run failed"},
            {"id": "r2", "traceId": "b" * 32, "type": "AGENT", "name": "coder", "startTime": "2026-11-30T06:03:00Z",
             "endTime": "2026-11-30T06:04:00Z", "metadata": {"status": "completed", "run_id": "x2", "agent": "coder"}}]}
    monkeypatch.setattr(LR, "_get", fake_get)
    s = LR.session("14")
    assert s["total_usd"] == 1.5 and s["trace_count"] == 2              # Langfuse's session total, as given
    a, b = s["traces"]
    assert (a["cost_usd"], a["status"], a["reason"], a["model_calls"], a["tool_calls"]) == (1.25, "failed", "the run failed", 4, 3)
    assert b["cost_usd"] == 0.25 and b["url"] == "http://lf/project/P/traces/" + "b" * 32
    one_run = LR.session("14", run_id="x2")
    assert [t["run_id"] for t in one_run["traces"]] == ["x2"] and one_run["run_total"]["cost_usd"] == 0.25
    assert set(asked) <= {"/api/public/v2/metrics", "/api/public/v2/observations"}


def test_langfuse_reader_refuses_when_langfuse_is_off():
    import pytest
    from changeintel import langfuse_read as LR
    with pytest.raises(LR.LangfuseUnavailable):
        LR.overview()


def test_reconcile_resends_only_traces_whose_langfuse_totals_differ(tmp_path, monkeypatch):
    t0 = time.time() - 100
    write_transcript(tmp_path, t0)
    monkeypatch.setenv("CI_TRANSCRIPTS_DIR", str(tmp_path))
    store = Store(tmp_path / "db.sqlite")
    make_run(store, t0)
    monkeypatch.setattr(TR, "settings", lambda: {"host": "http://lf", "public_key": "p", "secret_key": "s"})
    obs = TR.build_run(store, "r1", TR.load_runs(store))["_observations"]
    by_trace = {}
    for o in obs:
        by_trace.setdefault(o["trace_id"], []).append(o)
    good, stale = list(by_trace)
    from changeintel import langfuse_read as LR
    rows = [{"traceId": good, "sum_totalCost": sum((o.get("cost") or {}).get("total", 0) for o in by_trace[good]), "count_count": len(by_trace[good])},
            {"traceId": stale, "sum_totalCost": 0.0001, "count_count": len(by_trace[stale])},
            {"traceId": "f" * 32, "sum_totalCost": 0, "count_count": 1}]
    monkeypatch.setattr(LR, "metrics", lambda *a, **k: rows)
    sent, deleted = [], []
    monkeypatch.setattr(TR, "send", lambda o, cfg=None, **k: sent.append({x["trace_id"] for x in o}) or len(o))
    import httpx
    monkeypatch.setattr(httpx, "delete", lambda url, **k: deleted.append(url))
    out = TR.reconcile(store)
    assert sent == [{stale}]                                   # only the trace whose total differs
    assert deleted == ["http://lf/api/public/traces/" + "f" * 32]
    assert [x["action"] for x in out] == ["re-sent", "deleted (not built by the engine)"]
