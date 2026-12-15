"""Flat, read-only rows about runs for dashboards (Grafana reads them through the Infinity data source).

Grafana runs in Docker and cannot safely open the engine's SQLite file (a WAL database shared across the
VM boundary), so the engine serves what the dashboards need as JSON:

- `run_rows`:     one row per run: state, analysis reviews, approval, risk, implementation, tests, scope, PR.
- `stage_rows`:   one row per finished stage of a run, with its duration.
- `stage_summary`: per stage: how many runs, average / median / longest duration, failures.
- `approval_rows`: every gate decision.

LLM spend is not here: Grafana reads it from LiteLLM's own database, which is the source of truth for cost.
"""
from __future__ import annotations

import statistics
from datetime import datetime, timezone

from .store import Store

# Pipeline order, for sorting the per-stage summary
STAGE_ORDER = ["ticket", "requirements", "retrieval", "scope", "impact", "plan", "test_plan", "risk", "approval",
               "branch", "baseline", "implementation", "testing", "repair", "graph_update", "pull_request",
               "ticket_update"]


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds") if ts else None


def _count(v) -> int | None:
    return len(v) if isinstance(v, (list, dict)) else v


def _all_runs(store: Store) -> list[dict]:
    out = []
    for row in store.list_runs(limit=100_000):
        run = store.get_run(row["id"])
        if run:
            run.setdefault("updated_at", row["updated_at"])
            out.append(run)
    return out


def _analysis_reviews(run: dict) -> dict:
    rounds = rejected = open_docs = 0
    for art in (run.get("artifacts") or {}).values():
        reviews = art.get("reviews") or []
        rounds = max(rounds, max((r.get("round") or 0 for r in reviews), default=0))
        rejected += sum(1 for r in reviews if r.get("verdict") == "REJECTED")
        if reviews and reviews[-1].get("verdict") == "REJECTED":
            open_docs += 1
    return {"analysis_review_rounds": rounds, "analysis_rejections": rejected, "docs_with_open_issues": open_docs}


def _gate(run: dict, name: str) -> dict:
    return next((g for g in run.get("gates") or [] if g.get("gate") == name), {})


def _implementation(run: dict) -> dict:
    im = run.get("implementation") or {}
    if not im:
        return {"implemented": False}
    reviews = im.get("code_reviews") or []
    rounds = im.get("test_rounds") or []
    last = rounds[-1] if rounds else {}
    counts, summary = last.get("counts") or {}, last.get("summary") or {}
    base = {}
    for mod in ((im.get("baseline") or {}).get("modules") or {}).values():
        s = mod.get("summary") or {}
        for k in ("total", "passed"):
            base[k] = base.get(k, 0) + (s.get(k) or 0)
    pva = im.get("planned_vs_actual") or {}
    expected, actual = pva.get("expected") or {}, pva.get("actual") or {}
    findings = (im.get("scope_audit") or {}).get("findings") or []
    pr = im.get("pr") or {}
    return {
        "implemented": True,
        "impl_cost_usd": round(float(im.get("cost_usd") or 0), 4),
        "code_review_rounds": len(reviews),
        "code_review_final": reviews[-1].get("verdict") if reviews else None,
        "repairs": len(im.get("repairs") or []),
        "test_rounds": len(rounds),
        "baseline_total": base.get("total"),
        "baseline_passed": base.get("passed"),
        "final_total": summary.get("total"),
        "final_passed": summary.get("passed"),
        "new_failures": last.get("blocking"),
        "regressions": counts.get("regression"),
        "preexisting_failures": counts.get("preexisting"),
        "fixed_tests": counts.get("fixed"),
        "tests_added": _count((im.get("actual") or {}).get("tests_added")),
        "planned_files": expected.get("files"),
        "actual_files": actual.get("files"),
        "planned_tests": expected.get("tests"),
        "actual_tests": actual.get("tests"),
        "unplanned_files": len(pva.get("unexpected") or []),
        "planned_not_done": len(pva.get("not_done") or []),
        "deferred_steps": len(pva.get("deferred_steps") or []),
        "scope_flags": sum(1 for f in findings if f.get("decision") == "flag"),
        "scope_blocks": sum(1 for f in findings if f.get("decision") == "block"),
        "verified": bool((im.get("verdict") or {}).get("ok")),
        "pr_number": pr.get("number"),
        "pr_url": pr.get("url"),
        "pr_created": _iso(pr.get("created_at")),
    }


def run_rows(store: Store) -> list[dict]:
    rows = []
    for run in _all_runs(store):
        risk, gate = run.get("risk") or {}, _gate(run, "analysis")
        created, updated = run.get("created_at"), run.get("updated_at")
        analysis_cost = round(float(run.get("llm_cost_usd") or 0), 4)
        row = {
            "run_id": run["id"], "ticket": str(run.get("ticket_id")),
            "label": f"#{run.get('ticket_id')} · {run['id'][:6]}", "title": run.get("title"),
            "state": run.get("state"), "stage": run.get("stage"),
            "created": _iso(created), "updated": _iso(updated),
            "hours_open": round((updated - created) / 3600, 2) if created and updated else None,
            "risk_score": risk.get("score"), "risk_level": risk.get("level"),
            "analysis_cost_usd": analysis_cost,
            "analysis_decision": gate.get("status"), "decided_by": gate.get("decided_by"),
            "decided_at": _iso(gate.get("decided_at")),
            "paused_for": run.get("limit_kind") if run.get("state") == "paused_limit" else None,
            "llm_key": (run.get("llm_gateway") or {}).get("key_alias"),
            **_analysis_reviews(run),
            **_implementation(run),
        }
        row["engine_cost_usd"] = round(analysis_cost + (row.get("impl_cost_usd") or 0), 4)
        rows.append(row)
    return rows


def stage_rows(store: Store) -> list[dict]:
    rows = []
    for run in _all_runs(store):
        for name, st in (run.get("stages") or {}).items():
            start, end = st.get("started"), st.get("finished")
            if not (start and end) or end < start or st.get("status") not in ("done", "failed", "rejected"):
                continue
            rows.append({"run_id": run["id"], "ticket": str(run.get("ticket_id")), "stage": name,
                         "status": st.get("status"), "started": _iso(start), "seconds": round(end - start, 1)})
    return rows


def stage_summary(store: Store) -> list[dict]:
    by: dict[str, list[dict]] = {}
    for r in stage_rows(store):
        by.setdefault(r["stage"], []).append(r)
    out = []
    for name, rs in by.items():
        secs = [r["seconds"] for r in rs]
        out.append({"stage": name, "runs": len(rs), "failed": sum(1 for r in rs if r["status"] == "failed"),
                    "avg_seconds": round(statistics.fmean(secs), 1), "median_seconds": round(statistics.median(secs), 1),
                    "max_seconds": round(max(secs), 1)})
    order = {s: i for i, s in enumerate(STAGE_ORDER)}
    return sorted(out, key=lambda r: order.get(r["stage"], len(order)))


def approval_rows(store: Store) -> list[dict]:
    rows = []
    for run in _all_runs(store):
        for a in store.approvals(run["id"]):
            rows.append({"run_id": run["id"], "ticket": str(run.get("ticket_id")), "gate": a["gate"],
                         "decision": a["decision"], "actor": a.get("actor"), "comment": a.get("comment"),
                         "at": _iso(a["ts"])})
    return sorted(rows, key=lambda r: r["at"] or "", reverse=True)


IN_PROGRESS = {"analyzing", "approved", "implementing", "ready_for_pr", "needs_review", "publishing"}


def summary(store: Store) -> list[dict]:
    """One row of headline numbers (a list, so table-shaped readers handle it the same way)."""
    rows = run_rows(store)
    impl = [r for r in rows if r.get("implemented")]
    to_pr = [r["hours_open"] for r in rows if r["state"] == "pr_created" and r.get("hours_open") is not None]
    decided = [r for r in rows if r.get("analysis_decision") in ("approved", "rejected")]
    n = lambda pred: sum(1 for r in rows if pred(r))
    avg = lambda xs: round(statistics.fmean(xs), 2) if xs else None
    return [{
        "runs": len(rows),
        "in_progress": n(lambda r: r["state"] in IN_PROGRESS),
        "awaiting_approval": n(lambda r: r["state"] == "awaiting_approval"),
        "prs_created": n(lambda r: r["state"] == "pr_created"),
        "failed": n(lambda r: r["state"] == "failed"),
        "rejected": n(lambda r: r["state"] == "rejected"),
        "paused": n(lambda r: r["state"] == "paused_limit"),
        "approval_rate": round(sum(1 for r in decided if r["analysis_decision"] == "approved") / len(decided), 3)
        if decided else None,
        "median_hours_to_pr": round(statistics.median(to_pr), 1) if to_pr else None,
        "implemented": len(impl),
        "verified": sum(1 for r in impl if r.get("verified")),
        "new_failures": sum(r.get("new_failures") or 0 for r in impl),
        "regressions": sum(r.get("regressions") or 0 for r in impl),
        "tests_added": sum(r.get("tests_added") or 0 for r in impl),
        "avg_code_review_rounds": avg([r["code_review_rounds"] for r in impl]),
        "approved_by_code_review": sum(1 for r in impl if r.get("code_review_final") == "APPROVED"),
        "scope_flags": sum(r.get("scope_flags") or 0 for r in impl),
        "avg_risk_score": avg([r["risk_score"] for r in rows if r.get("risk_score") is not None]),
        "engine_cost_usd": round(sum(r.get("engine_cost_usd") or 0 for r in rows), 4),
    }]

# ── Grafana ─────────────────────────────────────────────────────
GRAFANA_URL_ENV = "CI_GRAFANA_URL"
DASHBOARDS = [
    {"uid": "ci-llm-spend", "title": "LLM spend & budgets", "about": "Spend per agent, model, day and run; budget used"},
    {"uid": "ci-pipeline", "title": "Pipeline health", "about": "Runs by state, time per stage, approvals, PRs"},
    {"uid": "ci-quality", "title": "Code quality & tests", "about": "Test results, reviews, risk, planned vs actual"},
    {"uid": "ci-services", "title": "Services", "about": "Engine, LiteLLM, Backstage and Langfuse up/down; API latency"},
    {"uid": "ci-logs", "title": "Logs", "about": "Search the logs of every service; errors by service"},
]


def grafana_url() -> str:
    import os
    return os.environ.get(GRAFANA_URL_ENV, "http://127.0.0.1:3001").rstrip("/")


def dashboard_links() -> dict:
    base = grafana_url()
    return {"url": base, "dashboards": [{**d, "url": f"{base}/d/{d['uid']}"} for d in DASHBOARDS],
            # one run's spend and test results: append the run id
            "run_url_template": f"{base}/d/ci-llm-spend?var-run={{run_id}}"}
