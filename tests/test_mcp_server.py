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
        if p == "/runs":
            return httpx.Response(200, json=[{**RUN, "id": "r1"}, {**RUN, "id": "r0", "ticket_id": "15"}])
        if p == "/runs/r1":
            return httpx.Response(200, json=RUN)
        if p.startswith("/runs/"):
            return httpx.Response(404, json={"detail": "run not found"})
        return httpx.Response(404, json={"detail": f"no route {p}"})


@pytest.fixture()
def engine(monkeypatch):
    fake = FakeEngine()
    monkeypatch.setattr(M, "_transport", httpx.MockTransport(fake))
    return fake


def test_every_tool_is_read_only():
    tools = asyncio.run(M.mcp.list_tools())
    assert {t.name for t in tools} == {"find_code", "code_details", "what_breaks", "tests_covering", "repo_overview",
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
