"""Reads costs and traces back from Langfuse for Backstage. Langfuse does the adding up.

Every number here comes from Langfuse itself:
  - totals per session (ticket), per trace, per model and per agent: the metrics API (/api/public/v2/metrics),
    which sums the observations' costs and tokens and counts traces;
  - trace names, times, status and the steps inside a trace: the observations API (/api/public/v2/observations).
This module only asks and reshapes the answers; it never adds costs itself.

Langfuse v4 "events_only" keeps each re-sent version of an observation until it merges them, so a trace's root can
briefly appear twice; the newest one wins (a finished status beats "running").
"""
from __future__ import annotations

import json
import threading
import time

import httpx

from .tracing import settings

FROM, TO = "2020-01-01T00:00:00Z", "2100-01-01T00:00:00Z"
_cache: dict = {}
_lock = threading.Lock()
CACHE_S = 8.0


class LangfuseUnavailable(RuntimeError):
    pass


def _cfg() -> dict:
    s = settings()
    if s is None:
        raise LangfuseUnavailable("Langfuse is not configured")
    return s


def _get(path: str, params: dict) -> dict:
    s = _cfg()
    key = (path, json.dumps(params, sort_keys=True))
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_S:
            return hit[1]
    try:
        r = httpx.get(s["host"] + path, params=params, auth=(s["public_key"], s["secret_key"]), timeout=30)
    except httpx.HTTPError as e:
        raise LangfuseUnavailable(f"Langfuse is not reachable at {s['host']} ({e.__class__.__name__})") from e
    if r.status_code != 200:
        raise LangfuseUnavailable(f"Langfuse answered {r.status_code}: {r.text[:200]}")
    data = r.json()
    with _lock:
        _cache[key] = (time.time(), data)
    return data


def metrics(measures: list[tuple[str, str]], dimensions: list[str] = (), filters: list[tuple] = (),
            order: str | None = None, limit: int = 1000) -> list[dict]:
    """Langfuse aggregates: measures [(measure, aggregation)], filters [(column, operator, value, type)]."""
    q = {"view": "observations", "fromTimestamp": FROM, "toTimestamp": TO,
         "metrics": [{"measure": m, "aggregation": a} for m, a in measures],
         "dimensions": [{"field": d} for d in dimensions],
         "filters": [{"column": c, "operator": op, "value": v, "type": t} for c, op, v, t in filters],
         "config": {"row_limit": limit}}
    if dimensions:
        q["orderBy"] = [{"field": order or f"{measures[0][1]}_{measures[0][0]}", "direction": "desc"}]
    return _get("/api/public/v2/metrics", {"query": json.dumps(q)}).get("data", [])


def observations(**params) -> list[dict]:
    out, page = [], 1
    while True:
        d = _get("/api/public/v2/observations", {**params, "limit": 1000, "page": page})
        rows = d.get("data", [])
        out += rows
        meta = d.get("meta") or {}
        if not rows or len(rows) < 1000 or page >= int(meta.get("totalPages") or page):
            return out
        page += 1


def _s(ticket: str) -> tuple:
    return ("sessionId", "=", f"ticket-{ticket}", "string")


def _base(s: dict) -> str:
    return f"{s['host']}/project/{s['project_id']}" if s.get("project_id") else s["host"]


def _dedupe_roots(rows: list[dict]) -> dict[str, dict]:
    best: dict[str, dict] = {}
    for o in rows:
        cur = best.get(o["traceId"])
        status = (o.get("metadata") or {}).get("status")
        rank = (o.get("endTime") or "", status != "running")
        if cur is None or rank >= cur["_rank"]:
            best[o["traceId"]] = {**o, "_rank": rank}
    return best


def _t(iso: str | None) -> float | None:
    if not iso:
        return None
    from datetime import datetime
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def overview() -> dict:
    """All tickets: Langfuse's totals per session and per model."""
    s = _cfg()
    base = _base(s)
    total = metrics([("totalCost", "sum"), ("totalTokens", "sum"), ("traceId", "uniq")])
    by_session = metrics([("totalCost", "sum"), ("totalTokens", "sum"), ("traceId", "uniq")], ["sessionId"])
    by_model = metrics([("totalCost", "sum"), ("totalTokens", "sum")], ["providedModelName"],
                       [("type", "=", "GENERATION", "string")])
    by_session_model = metrics([("totalCost", "sum")], ["sessionId", "providedModelName"],
                               [("type", "=", "GENERATION", "string")])
    t = total[0] if total else {}
    sessions = []
    for r in by_session:
        sid = r.get("sessionId") or ""
        if not sid.startswith("ticket-"):
            continue
        sessions.append({"ticket_id": sid[len("ticket-"):], "session_id": sid, "cost_usd": r.get("sum_totalCost") or 0,
                         "tokens": r.get("sum_totalTokens") or 0, "traces": r.get("uniq_traceId") or 0,
                         "by_model": {m["providedModelName"]: m["sum_totalCost"] for m in by_session_model
                                      if m.get("sessionId") == sid and m.get("providedModelName")},
                         "url": f"{base}/sessions/{sid}"})
    return {"source": "langfuse", "url": base, "total_usd": t.get("sum_totalCost") or 0,
            "tokens": t.get("sum_totalTokens") or 0, "traces": t.get("uniq_traceId") or 0,
            "by_model": {m["providedModelName"]: m["sum_totalCost"] for m in by_model if m.get("providedModelName")},
            "sessions": sessions, "cost_basis": "API-equivalent (runs use the Claude subscription)"}


def session(ticket: str, run_id: str | None = None) -> dict:
    """One ticket: Langfuse's total for the session and every trace in it with its own total and status."""
    s = _cfg()
    base = _base(s)
    f = [_s(ticket)]
    tot = metrics([("totalCost", "sum"), ("totalTokens", "sum"), ("traceId", "uniq")], filters=f)
    per_trace = {r["traceId"]: r for r in metrics([("totalCost", "sum"), ("totalTokens", "sum"), ("count", "count")],
                                                  ["traceId"], f)}
    per_type = metrics([("count", "count")], ["traceId", "type"], f)
    by_model = metrics([("totalCost", "sum")], ["providedModelName"], f + [("type", "=", "GENERATION", "string")])
    roots = _dedupe_roots(observations(sessionId=f"ticket-{ticket}", isRootObservation="true",
                                       fields="core,basic,metadata"))
    traces = []
    for trace_id, o in roots.items():
        md = o.get("metadata") or {}
        if run_id and md.get("run_id") != run_id:
            continue
        agg = per_trace.get(trace_id, {})
        kinds = {r["type"]: r["count_count"] for r in per_type if r["traceId"] == trace_id}
        start, end = _t(o.get("startTime")), _t(o.get("endTime"))
        traces.append({
            "trace_id": trace_id, "name": md.get("attributes.langfuse.trace.name") or o.get("name"),
            "agent": md.get("agent") or o.get("name"), "kind": md.get("kind"), "phase": md.get("phase"),
            "run_id": md.get("run_id"), "run_no": md.get("run_no"), "status": md.get("status") or "completed",
            "reason": o.get("statusMessage") or None, "start": start, "end": end,
            "duration_s": (end - start) if start and end else None,
            "cost_usd": agg.get("sum_totalCost") or 0, "tokens": agg.get("sum_totalTokens") or 0,
            "observations": agg.get("count_count") or 0, "model_calls": kinds.get("GENERATION", 0),
            "tool_calls": kinds.get("TOOL", 0), "subagents": kinds.get("AGENT", 0) - (1 if o.get("type") == "AGENT" else 0),
            "url": f"{base}/traces/{trace_id}"})
    traces.sort(key=lambda t: t["start"] or 0)
    run_total = None
    if run_id:                                    # Langfuse totals the run's traces too
        ids = [t["trace_id"] for t in traces]
        r = metrics([("totalCost", "sum"), ("totalTokens", "sum")], filters=[("traceId", "any of", ids, "stringOptions")]) if ids else []
        run_total = {"run_id": run_id, "cost_usd": (r[0].get("sum_totalCost") if r else 0) or 0,
                     "tokens": (r[0].get("sum_totalTokens") if r else 0) or 0, "traces": len(ids)}
    t = tot[0] if tot else {}
    first = next(iter(roots.values()), {})
    return {"source": "langfuse", "ticket_id": ticket, "session_id": f"ticket-{ticket}",
            "title": (first.get("metadata") or {}).get("title"),
            "total_usd": t.get("sum_totalCost") or 0, "tokens": t.get("sum_totalTokens") or 0,
            "trace_count": t.get("uniq_traceId") or 0,
            "by_model": {m["providedModelName"]: m["sum_totalCost"] for m in by_model if m.get("providedModelName")},
            "traces": traces, "run_total": run_total, "url": f"{base}/sessions/ticket-{ticket}",
            "cost_basis": "API-equivalent (runs use the Claude subscription)"}


def trace(trace_id: str) -> dict:
    """Inside one trace: Langfuse's cost per agent, per agent run (subagent call) and the steps in order."""
    s = _cfg()
    base = _base(s)
    f = [("traceId", "=", trace_id, "string")]
    gen = f + [("type", "=", "GENERATION", "string")]
    agents = metrics([("totalCost", "sum"), ("inputTokens", "sum"), ("outputTokens", "sum"), ("count", "count")],
                     ["name", "providedModelName"], gen)
    per_parent = {r["parentObservationId"]: r for r in
                  metrics([("totalCost", "sum"), ("count", "count")], ["parentObservationId"], gen)}
    tools_per_parent = {r["parentObservationId"]: r["count_count"] for r in
                        metrics([("count", "count")], ["parentObservationId"], f + [("type", "=", "TOOL", "string")])}
    rows = observations(traceId=trace_id, fields="core,basic,metadata")
    latest: dict[str, dict] = {}
    for o in rows:
        if o["id"] not in latest or (o.get("endTime") or "") >= (latest[o["id"]].get("endTime") or ""):
            latest[o["id"]] = o
    steps = []
    for o in latest.values():
        typ = o.get("type")
        if typ not in ("AGENT", "EVENT", "SPAN", "CHAIN", "TOOL") and not (typ == "GENERATION" and o.get("parentObservationId") is None):
            continue
        md = o.get("metadata") or {}
        own = per_parent.get(o["id"], {})
        start, end = _t(o.get("startTime")), _t(o.get("endTime"))
        steps.append({"id": o["id"], "type": typ.lower(), "name": o.get("name"), "level": o.get("level"),
                      "root": o.get("parentObservationId") is None, "start": start, "end": end,
                      "duration_s": (end - start) if start and end else None,
                      "cost_usd": own.get("sum_totalCost") or (o.get("totalCost") or 0 if typ == "GENERATION" else 0),
                      "model_calls": own.get("count_count") or 0, "tool_calls": tools_per_parent.get(o["id"], 0),
                      "human": (o.get("name") or "").startswith("human · "), "stage": md.get("stage")})
    steps.sort(key=lambda x: (x["start"] or 0, not x["root"]))
    return {"source": "langfuse", "trace_id": trace_id, "url": f"{base}/traces/{trace_id}",
            "agents": [{"agent": r["name"], "model": r.get("providedModelName"), "cost_usd": r.get("sum_totalCost") or 0,
                        "input_tokens": r.get("sum_inputTokens") or 0, "output_tokens": r.get("sum_outputTokens") or 0,
                        "model_calls": r.get("count_count") or 0} for r in agents],
            "steps": steps}
