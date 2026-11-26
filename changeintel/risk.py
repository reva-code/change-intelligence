"""Explainable change-risk score. Every point is attributed to a named factor with evidence."""
from __future__ import annotations

import math

from .store import Graph


def _sat(x: float, half: float, max_points: float) -> float:
    """Saturating curve: `half` is the raw amount that earns half the points; never quite reaches max,
    so a huge change still scores higher than a big one."""
    return max_points * (1 - 0.5 ** (max(x, 0) / half)) if half > 0 else 0.0


def _factor(name: str, points: float, max_points: float, detail: str, evidence: list | None = None,
            raw: float | None = None) -> dict:
    return {"name": name, "points": round(min(points, max_points), 1), "max": max_points, "detail": detail,
            "evidence": evidence or [], "raw": raw}


def score(g: Graph, impact: dict, plan: dict | None = None, baselines: list[dict] | None = None,
          ci_status: dict | None = None) -> dict:
    c = impact["counts"]
    seeds = [s["node_id"] for s in impact["seeds"] if s["node_id"] in g.nodes]
    planned_files = sorted({f for step in (plan or {}).get("steps", []) for f in step.get("files", [])})
    new_files = sorted({f for step in (plan or {}).get("steps", []) for f in step.get("new_files", [])})
    n_files = len(planned_files) + len(new_files) or c["files"]
    factors = []

    factors.append(_factor("Files changed", _sat(n_files, 10, 12), 12,
                           f"{n_files} file(s) planned to change" if planned_files or new_files
                           else f"{n_files} file(s) in the impact set (no plan yet)", planned_files + new_files))
    dep_raw = c["high"] + c["medium"] * 0.5 + c["low"] * 0.1
    factors.append(_factor("Dependent components", _sat(dep_raw, 10, 14), 14,
                           f"{c['high']} high, {c['medium']} medium, {c['low']} low impact components",
                           [x["name"] for x in impact["components"] if x["level"] != "LOW"][:12]))

    api_eps = [e for e in impact["endpoints"] if e["level"] in ("HIGH", "MEDIUM")]
    new_eps = [e for step in (plan or {}).get("steps", []) for e in step.get("new_endpoints", [])]
    factors.append(_factor("Public API surface", _sat(len(api_eps) + 1.5 * len(new_eps), 4, 15), 15,
                           f"{len(api_eps)} existing endpoint(s) change behaviour or shape; {len(new_eps)} new",
                           [e["name"] for e in api_eps] + new_eps))

    tables = [t for t in impact["tables"] if t["level"] in ("HIGH", "MEDIUM")]
    schema_seed = any(s["change"] == "schema" for s in impact["seeds"])
    db_mods = {g.nodes[f"module:{t['module']}"].attrs.get("ddl_auto") for t in tables if f"module:{t['module']}" in g.nodes}
    migrations = any(n.kind == "file" and n.attrs.get("role") == "migration" and n.module in {t["module"] for t in tables}
                     for n in g.nodes.values())
    db_detail = f"{len(tables)} table(s) affected"
    if tables:
        db_detail += "; schema managed by " + ("Flyway migrations" if migrations else f"hibernate ddl-auto={','.join(sorted(d for d in db_mods if d)) or '?'}")
    factors.append(_factor("Database", _sat(len(tables) + (1 if schema_seed and tables else 0), 2, 14), 14, db_detail,
                           [t["name"] for t in tables]))

    xs = [s for s in impact["services"] if s["cross_service"]]
    consumers = [i for i in impact["impacted"] if any(e["kind"] == "HTTP_CALLS" for e in i["path"][-1:])]
    new_deps = impact.get("new_dependencies", [])
    detail = f"{len(xs)} other service(s) reached through HTTP/events"
    if new_deps:
        detail += f"; {len(new_deps)} new call(s) into " + ", ".join(sorted({d['to_module'] for d in new_deps}))
    factors.append(_factor("Downstream services", _sat(len(xs) * 2 + len(consumers) * 0.5 + len(new_deps), 3, 15), 15, detail,
                           [f"{s['module']} ({'new dependency' if s.get('new_dependency') else s['level']})" for s in xs]))

    ext = impact["externals"]
    factors.append(_factor("External integrations", _sat(len(ext), 1.5, 6), 6, f"{len(ext)} external system(s) on an impact path",
                           [e["name"] for e in ext]))

    missing = impact["tests"]["missing"]
    p1 = [m for m in missing if m.get("priority") == "P1"]
    p2 = [m for m in missing if m.get("priority") == "P2"]
    factors.append(_factor("Test gaps", _sat(len(p1) + 0.3 * len(p2) + 0.05 * (len(missing) - len(p1) - len(p2)), 4, 12), 12,
                           f"{len(missing)} affected method(s) without a direct test: {len(p1)} on the change path (P1), "
                           f"{len(p2)} nearby (P2)", [m["name"] for m in (p1 + p2)][:12]))

    cx = [(g.nodes[s].attrs.get("complexity") or 0, g.nodes[s].name) for s in seeds if g.nodes[s].kind == "method"]
    cls_cx = []
    for s in seeds:
        if g.nodes[s].kind == "class":
            cls_cx += [(g.nodes[m].attrs.get("complexity") or 0, g.nodes[m].name) for m in g.children(s)
                       if g.nodes[m].kind == "method"]
    worst = sorted(cx + cls_cx, reverse=True)[:3]
    factors.append(_factor("Code complexity", _sat(max([w[0] for w in worst], default=0), 12, 6), 6,
                           "highest cyclomatic complexity among changed code: " + (f"{worst[0][0]} ({worst[0][1]})" if worst else "n/a"),
                           [f"{w[1]}: {w[0]}" for w in worst]))

    seed_files = {g.nodes[s].file for s in seeds if g.nodes[s].file}
    churn = sum(g.nodes.get(f"file:{f}").attrs.get("churn", 0) for f in seed_files if g.nodes.get(f"file:{f}"))
    fixes = sum(g.nodes.get(f"file:{f}").attrs.get("fix_commits", 0) for f in seed_files if g.nodes.get(f"file:{f}"))
    factors.append(_factor("Change history", _sat(fixes * 2 + churn * 0.5, 5, 6), 6,
                           f"{fixes} fix commit(s), {churn} commit(s) in the last 100 touching the changed files",
                           sorted(seed_files)))

    repo = next((n for n in g.nodes.values() if n.kind == "repository"), None)
    ci = [n for n in g.nodes.values() if n.kind == "ci"]
    ci_no_tests = repo is not None and (repo.attrs.get("tests_skipped_by_default") or not any(n.attrs.get("runs_tests") for n in ci))
    impacted_modules = {s["module"] for s in impact["services"]}
    red = [b for b in (baselines or []) if b["module"] in impacted_modules and b["summary"].get("failed", 0) + b["summary"].get("errors", 0) > 0]
    ci_red = (ci_status or {}).get("state") == "failure"
    pts = (4 if ci_no_tests else 0) + (3 if red else 0) + (3 if ci_red else 0)
    detail = []
    if ci_red:
        detail.append(f"CI is already failing on the base commit: {(ci_status.get('errors') or ['see CI'])[0][:160]}")
    if ci_no_tests:
        detail.append("tests are skipped by default (root pom) so CI never runs them")
    for b in red:
        detail.append(f"{b['module']}: {b['summary'].get('failed', 0) + b['summary'].get('errors', 0)} of {b['summary'].get('total', 0)} tests already failing")
    factors.append(_factor("Safety net", pts, 10, "; ".join(detail) or "CI runs tests and baseline is green"))

    total = round(100 * sum(f["points"] for f in factors) / sum(f["max"] for f in factors))
    lvl = "HIGH" if total >= 55 else "MEDIUM" if total >= 30 else "LOW"
    reasons = [f"{f['name']}: {f['detail']}" for f in sorted(factors, key=lambda f: -f["points"]) if f["points"] >= 3]
    return {"score": total, "level": lvl, "factors": factors, "reasons": reasons}
