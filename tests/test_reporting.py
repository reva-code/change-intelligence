"""Dashboard data: flat run rows, stage times, approvals, the summary, and Prometheus /metrics."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from changeintel import reporting
from changeintel.metrics import HttpMetrics
from changeintel.store import Store

T0 = 1_796_000_000.0
OBSERVABILITY = Path(__file__).resolve().parent.parent / "observability"


def _implemented_run() -> dict:
    return {
        "id": "4e474e729a", "ticket_id": "14", "title": "Pause limit", "state": "pr_created", "stage": "ticket_update",
        "created_at": T0,
        "stages": {"requirements": {"status": "done", "started": T0, "finished": T0 + 60},
                   "approval": {"status": "done", "started": T0 + 100, "finished": T0 + 3700},
                   "implementation": {"status": "running", "started": T0 + 5000, "finished": T0 + 4000},   # re-run
                   "testing": {"status": "done", "started": T0 + 6000, "finished": T0 + 6020}},
        "gates": [{"gate": "analysis", "status": "approved", "decided_by": "user:default/r", "decided_at": T0 + 3700}],
        "artifacts": {"functional-spec": {"reviews": [{"round": 1, "verdict": "REJECTED"}, {"round": 2, "verdict": "APPROVED"}]},
                      "technical-design": {"reviews": [{"round": 1, "verdict": "REJECTED"}, {"round": 2, "verdict": "REJECTED"}]}},
        "risk": {"score": 27, "level": "LOW"},
        "llm_cost_usd": 0.61,
        "llm_gateway": {"key_alias": "ticket-14 · 4e474e729a"},
        "implementation": {
            "cost_usd": 0.48,
            "code_reviews": [{"round": 1, "verdict": "REJECTED"}, {"round": 2, "verdict": "APPROVED"}],
            "repairs": [{"attempt": 1}],
            "test_rounds": [{"blocking": 0, "counts": {"regression": 0, "preexisting": 22, "fixed": 1},
                             "summary": {"total": 96, "passed": 74}}],
            "baseline": {"modules": {"svc": {"summary": {"total": 77, "passed": 55}}}},
            "actual": {"tests_added": ["t1", "t2", "t3"]},
            "planned_vs_actual": {"expected": {"files": 12, "tests": 25}, "actual": {"files": 13, "tests": 18},
                                  "unexpected": [{}, {}], "not_done": [{}], "deferred_steps": [{}]},
            "scope_audit": {"findings": [{"decision": "flag"}, {"decision": "allow"}]},
            "verdict": {"ok": True},
            "pr": {"number": 17, "url": "https://github.com/x/y/pull/17", "created_at": T0 + 7000},
        },
    }


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "ci.db")
    s.save_run(_implemented_run())
    s.save_run({"id": "r2", "ticket_id": "15", "title": "Middle name", "state": "awaiting_approval", "stage": "approval",
                "created_at": T0 + 10, "stages": {}, "gates": [{"gate": "analysis", "status": "pending"}]})
    s.save_run({"id": "r3", "ticket_id": "11", "title": "Old", "state": "failed", "stage": "scope", "created_at": T0 + 20,
                "stages": {"requirements": {"status": "failed", "started": T0 + 20, "finished": T0 + 50}}})
    s.add_approval("4e474e729a", "analysis", "approved", "user:default/r", "ok")
    return s


def test_run_rows_flatten_what_the_dashboards_show(store):
    rows = {r["run_id"]: r for r in reporting.run_rows(store)}
    r = rows["4e474e729a"]
    assert r["label"] == "#14 · 4e474e" and r["created"] == "2026-11-30T00:53:20+00:00"
    assert (r["analysis_review_rounds"], r["analysis_rejections"], r["docs_with_open_issues"]) == (2, 3, 1)
    assert (r["code_review_rounds"], r["code_review_final"], r["repairs"]) == (2, "APPROVED", 1)
    assert (r["baseline_passed"], r["baseline_total"], r["final_passed"], r["final_total"]) == (55, 77, 74, 96)
    assert (r["new_failures"], r["regressions"], r["preexisting_failures"], r["tests_added"]) == (0, 0, 22, 3)
    assert (r["planned_tests"], r["actual_tests"], r["unplanned_files"], r["planned_not_done"]) == (25, 18, 2, 1)
    assert r["scope_flags"] == 1 and r["pr_number"] == 17 and r["engine_cost_usd"] == 1.09
    assert rows["r2"]["implemented"] is False and "pr_number" not in rows["r2"]


def test_stage_times_skip_unfinished_and_rerun_stages(store):
    stages = {(r["run_id"], r["stage"]): r["seconds"] for r in reporting.stage_rows(store)}
    assert stages[("4e474e729a", "approval")] == 3600 and ("4e474e729a", "implementation") not in stages
    summary = {s["stage"]: s for s in reporting.stage_summary(store)}
    assert summary["requirements"]["runs"] == 2 and summary["requirements"]["failed"] == 1
    assert [s["stage"] for s in reporting.stage_summary(store)][:2] == ["requirements", "approval"]   # pipeline order


def test_summary_and_approvals(store):
    s = reporting.summary(store)[0]
    assert (s["runs"], s["prs_created"], s["awaiting_approval"], s["failed"]) == (3, 1, 1, 1)
    assert s["approval_rate"] == 1.0 and s["implemented"] == 1 and s["verified"] == 1 and s["tests_added"] == 3
    assert reporting.approval_rows(store)[0]["decision"] == "approved"


def test_http_metrics_exposition():
    m = HttpMetrics()
    m.observe("GET", "/runs/{rid}", 200, 0.03)
    m.observe("GET", "/runs/{rid}", 404, 3.0)
    text = "\n".join(m.lines())
    assert 'ci_http_requests_total{method="GET",route="/runs/{rid}",status="200"} 1' in text
    assert 'ci_http_request_duration_seconds_bucket{method="GET",route="/runs/{rid}",le="0.05"} 1' in text
    assert 'ci_http_request_duration_seconds_bucket{method="GET",route="/runs/{rid}",le="+Inf"} 2' in text
    assert 'ci_http_request_duration_seconds_count{method="GET",route="/runs/{rid}"} 2' in text


def test_api_endpoints_need_the_token_and_count_requests(store, tmp_path, monkeypatch):
    from changeintel.api import Context, Settings, create_app
    from changeintel.azure import FixtureBoards
    fx = tmp_path / "items.json"
    fx.write_text("[]")
    monkeypatch.setenv("CI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CI_SERVICE_TOKEN", "s3cret")
    monkeypatch.setenv("CI_GRAFANA_URL", "http://grafana.test/")
    ctx = Context(Settings(), boards=FixtureBoards(fx))
    ctx.store = store
    client = TestClient(create_app(ctx))
    h = {"x-ci-token": "s3cret"}
    assert client.get("/metrics").status_code == 401 and client.get("/reporting/runs").status_code == 401
    assert len(client.get("/reporting/runs", headers=h).json()) == 3
    assert [r["run_id"] for r in client.get("/reporting/runs?implemented=true", headers=h).json()] == ["4e474e729a"]
    assert client.get("/reporting/summary", headers=h).json()[0]["runs"] == 3
    d = client.get("/dashboards", headers=h).json()
    assert d["url"] == "http://grafana.test" and d["dashboards"][0]["url"] == "http://grafana.test/d/ci-llm-spend"
    text = client.get("/metrics", headers=h).text
    assert 'ci_runs{state="pr_created"} 1' in text and 'ci_runs{state="failed"} 1' in text
    assert re.search(r'ci_http_requests_total\{method="GET",route="/reporting/runs",status="200"\} 2', text)
    assert 'status="401"' in text and 'route="/metrics"' not in text


def test_dashboards_are_generated_from_the_builder_and_only_read():
    """The JSON in the repo matches build_dashboards.py, every panel uses a provisioned data source, and SQL only
    touches the columns the read-only login is granted."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("build_dashboards", OBSERVABILITY / "build_dashboards.py")
    b = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(b)
    granted = re.search(r"GRANT SELECT \((.*?)\)\s+ON \"LiteLLM_SpendLogs\"",
                        (OBSERVABILITY / "start.sh").read_text(), re.S).group(1)
    for d in (b.llm_spend(), b.pipeline(), b.quality(), b.services(), b.logs()):
        on_disk = json.loads((OBSERVABILITY / "grafana" / "dashboards" / f"{d['uid']}.json").read_text())
        assert on_disk == json.loads(json.dumps(d)), f"{d['uid']}.json is stale: run observability/build_dashboards.py"
        for p in d["panels"]:
            for t in p.get("targets", []):
                assert t["datasource"]["uid"] in {"litellm-db", "ci-engine", "prometheus", "loki"}
                sql = t.get("rawSql", "")
                assert not re.search(r"\b(insert|update|delete|drop|alter|grant)\b", sql, re.I)
                assert "messages" not in sql and "response" not in sql and "metadata" not in sql
                assert "s.*" not in sql and "SELECT *" not in sql.upper()
    assert "messages" not in granted and "response" not in granted and "metadata" not in granted
