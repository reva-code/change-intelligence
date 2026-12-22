"""The read-only MCP server, against a fake engine (httpx.MockTransport)."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from changeintel import mcp_server as M

SVC = "class:inv/x.ProductService"
SVC_PAUSE = "method:inv/x.ProductService#pauseProduct(String)"
CTL_PAUSE = "method:inv/x.ProductController#pauseProduct(String)"
NODES = [
    {"id": SVC, "kind": "class", "name": "ProductService", "module": "inv"},
    {"id": SVC_PAUSE, "kind": "method", "name": "ProductService.pauseProduct(String)", "module": "inv"},
    {"id": CTL_PAUSE, "kind": "method", "name": "ProductController.pauseProduct(String)", "module": "inv"},
]
RUN = {"id": "r1", "ticket_id": "14", "title": "Pause limit", "run_no": 2, "state": "awaiting_approval", "stage": "approval",
       "requirements": {"requirements": [{"id": "C1", "text": "At most two pauses"}]},
       "scope": {"seeds": [{"node_id": SVC_PAUSE, "change": "behavior"}], "additions": [{"name": "PauseLimit"}]},
       "plan": {"steps": [{"n": 1, "title": "Limit check", "files": ["A.java"], "new_files": ["B.java"]}]},
       "test_plan": {"cases": [{"id": "T1", "title": "third pause rejected", "test_class": "ProductServiceTest"}]},
       "risk": {"score": 27, "level": "LOW", "reasons": ["small change"]},
       "approvals": [],
       "artifacts": {"functional-spec": {"content": "# Functional specification", "reviews": [
           {"round": 1, "verdict": "REJECTED", "issues": ["C3 boundary undecided"]}]}}}


class FakeEngine:
    def __init__(self):
        self.calls = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append((req.method, req.url.path))
        p, q = req.url.path, req.url.params
        if p == "/graph/search":
            word = q["q"].lower()
            return httpx.Response(200, json=[n for n in NODES if word in n["name"].lower()])
        if p == "/graph/node":
            n = next(x for x in NODES if x["id"] == q["id"])
            return httpx.Response(200, json={"node": {**n, "line_start": 10, "file": "inv/P.java"}, "url": "https://gh/P.java#L10",
                                             "outgoing": {"CALLS": [{"name": f"m{i}"} for i in range(12)]}, "incoming": {},
                                             "children": [], "coverage": {"status": "direct", "tests": ["ProductServiceTest.t"]},
                                             "commits": []})
        if p == "/impact":
            body = json.loads(req.content)
            assert body["seeds"] == [{"node_id": SVC_PAUSE, "change": "signature"}]
            return httpx.Response(200, json={"impact": {
                "counts": {"impacted_nodes": 2}, "services": [{"module": "inv"}], "components": [{**NODES[0], "level": "HIGH", "score": 1.0}],
                "impacted": [{**NODES[2], "level": "HIGH", "score": 0.9, "depth": 1, "path": [SVC_PAUSE, CTL_PAUSE]}],
                "endpoints": [{"name": "POST /product/{}/pause"}], "tables": [], "events": [], "externals": [], "files": ["inv/P.java"],
                "tests": {"update": [{"name": "ProductServiceTest.t"}], "rerun": [], "missing": [{"name": "ProductController.pauseProduct"}]},
                "contract_warnings": []}})
        if p == "/semantic/search":
            assert q["q"] == "stop pausing too often" and q["sources"] == "code,run" and q["k"] == "5"
            return httpx.Response(200, json=[{"ref": f"code:{SVC_PAUSE}", "source": "code", "kind": "method",
                                              "title": "ProductService.pauseProduct", "url": "https://gh/P.java#L10",
                                              "score": 0.71, "snippet": "pauses a product", "module": "inv", "ticket": None}])
        if p == "/runs":
            return httpx.Response(200, json=[{**RUN, "id": "r1"}, {**RUN, "id": "r0", "ticket_id": "15"}])
        if p == "/runs/r1":
            return httpx.Response(200, json=RUN)
        if p.startswith("/runs/"):
            return httpx.Response(404, json={"detail": "run not found"})
        return httpx.Response(404, json={"detail": f"no route {p}"})


@pytest.fixture(autouse=True)
def traces(monkeypatch):
    """What the tools would send to Langfuse (the tests never send anything)."""
    sent: list[list] = []
    monkeypatch.setattr(M, "_sink", sent.append)
    return sent


@pytest.fixture()
def engine(monkeypatch):
    fake = FakeEngine()
    monkeypatch.setattr(M, "_transport", httpx.MockTransport(fake))
    return fake


def test_every_tool_is_read_only():
    tools = asyncio.run(M.mcp.list_tools())
    assert {t.name for t in tools} == {"semantic_search", "catalog_entity", "find_code", "code_details", "what_breaks", "tests_covering", "repo_overview",
                                      "list_runs", "run_summary", "run_document"}
    assert all(t.annotations.readOnlyHint and not t.annotations.destructiveHint for t in tools)


def test_names_resolve_the_way_a_developer_writes_them(engine):
    assert M.tests_covering("ProductService")["id"] == SVC                       # the class, not one of its methods
    assert M.tests_covering("ProductService.pauseProduct")["id"] == SVC_PAUSE
    assert M.tests_covering(CTL_PAUSE)["id"] == CTL_PAUSE                         # ids pass through
    with pytest.raises(M.EngineError, match="matches 2 nodes.*ProductController.pauseProduct"):
        M.tests_covering("pauseProduct")                                          # in two classes: ask which
    with pytest.raises(M.EngineError, match="no exact match for 'ProductServ'"):
        M.tests_covering("ProductServ")


def test_what_breaks_and_details_are_compact(engine):
    w = M.what_breaks(["ProductService.pauseProduct"], change="signature")
    assert w["changed"] == [SVC_PAUSE] and w["endpoints"] == ["POST /product/{}/pause"]
    assert w["impacted"][0]["path"] == [SVC_PAUSE, CTL_PAUSE]                     # every result says why
    assert w["tests"] == {"update": ["ProductServiceTest.t"], "rerun": [], "missing": ["ProductController.pauseProduct"]}
    d = M.code_details("ProductService")
    assert d["url"] == "https://gh/P.java#L10" and d["uses"]["CALLS"][-1] == "... 2 more"


def test_runs_and_documents(engine):
    assert [r["id"] for r in M.list_runs(ticket=14)] == ["r1"]
    s = M.run_summary("r1")
    assert s["acceptance_contract"] == ["C1: At most two pauses"] and s["plan"][0]["files"] == ["A.java", "B.java"]
    assert s["open_review_issues"] == {"functional-spec": ["C3 boundary undecided"]}
    doc = M.run_document("r1", "functional-spec")
    assert doc.startswith("# Functional specification") and "## Review round 1: REJECTED" in doc
    with pytest.raises(M.EngineError, match="has no technical-design yet"):
        M.run_document("r1", "technical-design")
    with pytest.raises(M.EngineError, match="run not found"):
        M.run_summary("nope")


def test_only_reads_and_the_impact_query_reach_the_engine(engine):
    M.what_breaks(["ProductService.pauseProduct"], change="signature")
    M.run_summary("r1")
    assert {m for m, _ in engine.calls} == {"GET", "POST"}
    assert [p for m, p in engine.calls if m == "POST"] == ["/impact"]             # a query; it changes nothing


def test_engine_down_gives_a_clear_error(monkeypatch):
    def down(req):
        raise httpx.ConnectError("refused")
    monkeypatch.setattr(M, "_transport", httpx.MockTransport(down))
    with pytest.raises(M.EngineError, match="not reachable.*python -m changeintel serve"):
        M.repo_overview()


# ── tracing to Langfuse ───────────────────────────────────────────────
def test_each_tool_call_is_one_trace_with_its_engine_requests(engine, traces):
    M.what_breaks(["ProductService.pauseProduct"], change="signature")
    assert len(traces) == 1
    root, *requests = traces[0]
    assert root["name"] == "what_breaks" and root["type"] == "tool" and root["parent"] is None
    assert root["input"] == {"nodes": ["ProductService.pauseProduct"], "change": "signature"}
    assert root["output"]["endpoints"] == ["POST /product/{}/pause"] and root.get("level") is None
    assert root["environment"] == "change-intelligence-mcp" and root["session"] == M.SESSION
    assert root["trace"]["name"] == "mcp · what_breaks" and root["trace"]["tags"] == ["mcp", "what_breaks"]
    assert root["metadata"]["engine_requests"] == 2 and root["metadata"]["duration_ms"] >= 0
    assert [(r["name"], r["metadata"]["status"]) for r in requests] == [("GET /graph/search", 200), ("POST /impact", 200)]
    assert all(r["parent"] == root["id"] and r["trace_id"] == root["trace_id"] for r in requests)
    assert requests[0]["input"] == {"q": "pauseproduct", "limit": 300}


def test_defaults_are_traced_and_every_call_gets_its_own_trace(engine, traces):
    M.list_runs()
    M.list_runs(ticket=14)
    assert [t[0]["input"] for t in traces] == [{"ticket": None, "limit": 20}, {"ticket": 14, "limit": 20}]
    assert traces[0][0]["trace_id"] != traces[1][0]["trace_id"]


def test_a_failed_call_is_traced_as_an_error(engine, traces):
    with pytest.raises(M.EngineError, match="run not found"):
        M.run_summary("nope")
    root, req = traces[0]
    assert root["level"] == "ERROR" and root["status"] == "run not found" and root.get("output") is None
    assert root["trace"]["output"] == {"error": "run not found"}
    assert req["metadata"]["status"] == 404 and req["level"] == "ERROR"


def test_engine_down_is_traced_too(monkeypatch, traces):
    monkeypatch.setattr(M, "_transport", httpx.MockTransport(lambda req: (_ for _ in ()).throw(httpx.ConnectError("x"))))
    with pytest.raises(M.EngineError):
        M.repo_overview()
    assert traces[0][1]["metadata"]["status"] == "unreachable"


def test_tracing_trouble_never_breaks_a_tool(engine, monkeypatch):
    def broken(_):
        raise RuntimeError("langfuse is down")
    monkeypatch.setattr(M, "_sink", broken)
    assert M.tests_covering("ProductService")["id"] == SVC


def test_tracing_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(M, "_sink", None)
    monkeypatch.setenv("CI_MCP_TRACE", "off")
    sink = M._get_sink()
    assert not isinstance(sink, M._Sender) and sink([]) is None


def test_traces_go_to_their_own_langfuse_environment():
    from changeintel import tracing
    obs = M._observations("find_code", {"query": "x"}, [], None, 1.0, 2.0, [])
    attrs = {a["key"]: a["value"] for a in tracing.to_otel(obs[0])["attributes"]}
    assert attrs["langfuse.environment"] == {"stringValue": "change-intelligence-mcp"}
    assert attrs["langfuse.trace.name"] == {"stringValue": "mcp · find_code"}
    run_obs = tracing._obs("r1", "k", "t" * 32, None, "stage", "span", 1, 2, session="ticket-1")
    assert {a["key"]: a["value"] for a in tracing.to_otel(run_obs)["attributes"]}["langfuse.environment"] == \
        {"stringValue": "change-intelligence"}                                     # the analysis runs keep theirs


# ── what Backstage shows ──────────────────────────────────────────────
def test_describe_lists_every_tool_with_inputs_an_example_and_how_to_connect():
    d = asyncio.run(M.describe())
    assert d["read_only"] and len(d["tools"]) == 10 and all(t["example"] for t in d["tools"])
    wb = next(t for t in d["tools"] if t["name"] == "what_breaks")
    assert wb["inputs"] == [
        {"name": "nodes", "type": "list of strings", "required": True, "default": None, "options": None},
        {"name": "change", "type": "string", "required": False, "default": "modify",
         "options": ["modify", "behavior", "signature", "remove", "schema", "add"]}]
    assert d["connect"].startswith("claude mcp add --scope user change-intel ") and d["connect"].endswith("-m changeintel mcp")


def test_mcp_usage_is_shaped_from_langfuse(monkeypatch):
    from changeintel import langfuse_read as L
    monkeypatch.setattr(L, "_cfg", lambda: {"host": "http://lf", "project_id": "p"})
    asked = []

    def metrics(measures, dimensions=(), filters=(), **kw):
        asked.append(list(filters))
        if not dimensions:
            return [{"count_count": 5, "uniq_uniqueSessionIds": 2, "uniq_uniqueUserIds": 1}]
        if any(f[0] == "level" for f in filters):
            return [{"name": "what_breaks", "count_count": 1}]
        return [{"name": "what_breaks", "count_count": 3, "avg_latency": 210.4, "p95_latency": 400},
                {"name": "find_code", "count_count": 2, "avg_latency": 20, "p95_latency": 30}]
    monkeypatch.setattr(L, "metrics", metrics)
    monkeypatch.setattr(L, "_get", lambda path, params: {"data": [
        {"name": "what_breaks", "startTime": "2026-12-15T06:49:34Z", "userId": "dev", "sessionId": "mcp-1", "latency": 0.21,
         "level": "ERROR", "statusMessage": "run not found", "input": "{}", "traceId": "abc"}]})
    u = L.mcp_usage()
    assert all(("environment", "=", "change-intelligence-mcp", "string") in f for f in asked)
    assert (u["calls"], u["sessions"], u["users"], u["errors"]) == (5, 2, 1, 1)
    assert u["tools"][0] == {"name": "what_breaks", "calls": 3, "errors": 1, "avg_ms": 210, "p95_ms": 400}
    assert u["recent"][0]["ok"] is False and u["recent"][0]["ms"] == 210 and u["recent"][0]["url"] == "http://lf/project/p/traces/abc"


def test_api_shows_the_tools_even_when_langfuse_is_down(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from changeintel import langfuse_read as L
    from changeintel.api import Context, Settings, create_app
    from changeintel.azure import FixtureBoards
    from changeintel.store import Store
    (tmp_path / "items.json").write_text("[]")
    monkeypatch.setenv("CI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CI_SERVICE_TOKEN", "s3cret")
    ctx = Context(Settings(), boards=FixtureBoards(tmp_path / "items.json"))
    ctx.store = Store(tmp_path / "ci.db")
    client = TestClient(create_app(ctx))
    assert client.get("/mcp").status_code == 401
    monkeypatch.setattr(L, "mcp_usage", lambda: (_ for _ in ()).throw(L.LangfuseUnavailable("Langfuse is not configured")))
    d = client.get("/mcp", headers={"x-ci-token": "s3cret"}).json()
    assert len(d["tools"]) == 10 and d["usage"] is None and d["usage_error"] == "Langfuse is not configured"
    monkeypatch.setattr(L, "mcp_usage", lambda: {"calls": 7})
    assert client.get("/mcp", headers={"x-ci-token": "s3cret"}).json()["usage"] == {"calls": 7}


def test_semantic_search_passes_the_filters_and_keeps_the_cite_ref(engine):
    hits = M.semantic_search("stop pausing too often", sources=["code", "run"], limit=5)
    assert hits == [{"ref": f"code:{SVC_PAUSE}", "source": "code", "kind": "method", "title": "ProductService.pauseProduct",
                     "url": "https://gh/P.java#L10", "score": 0.71, "snippet": "pauses a product", "module": "inv"}]


def test_ids_are_accepted_with_a_search_ref_prefix_or_without_their_kind(engine, monkeypatch):
    seen = []
    real = engine.__call__
    def fake(req):
        if req.url.path == "/graph/node":
            seen.append(req.url.params["id"])
            if req.url.params["id"] == "table:inv:product":
                return httpx.Response(200, json={"node": {"id": "table:inv:product"}})
            if req.url.params["id"] not in {n["id"] for n in NODES}:
                return httpx.Response(404, json={"detail": "node not found"})
        return real(req)
    monkeypatch.setattr(M, "_transport", httpx.MockTransport(fake))
    assert M._resolve(f"code:{SVC_PAUSE}") == SVC_PAUSE                    # semantic_search's ref, as it is
    assert M._resolve(SVC_PAUSE.split(":", 1)[1]) == SVC_PAUSE              # the kind cut off
    assert M._resolve("inv/x.ProductService") == SVC
    assert M._resolve("inv:product") == "table:inv:product"
    assert M._id_candidates("ProductService") == []                         # plain names still go to the name search
