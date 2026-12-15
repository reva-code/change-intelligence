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
    total = metrics([("totalCost", "sum"), ("totalTokens", "sum"), ("traceId", "uniq")],
                    filters=[("environment", "=", "change-intelligence", "string")])   # not the MCP tool calls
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


# ── comparing tickets and finding what is consistently expensive ─────────────────────────────────────────────

RULES = {
    "top3_in_every_ticket": "among the 3 most expensive agents in every compared ticket",
    "big_share": "takes 20% or more of the cost on average",
}
READS_A_LOT = 30_000          # input tokens per model call (whole conversation + files re-sent each call)
WRITES_A_LOT = 50_000         # output tokens per ticket
MANY_CALLS = 25               # model calls per ticket
WASTE_SHARE = 0.05            # cost in failed / paused agent sessions, as a share of the ticket


def compare(tickets: list[str], tests_for=None) -> dict:
    """Compare tickets agent by agent. Every cost, token and call count is Langfuse's; the rules only read them.

    Every complete run is a column (a ticket run twice gives two columns, so run-to-run variation shows); a ticket
    with no complete run shows its latest analysed run. Failed and paused sessions count as waste."""
    s = _cfg()
    base = _base(s)
    sids = [f"ticket-{t}" for t in tickets]
    in_tickets = ("sessionId", "any of", sids, "stringOptions")
    roots: dict[str, dict] = {}
    for sid in sids:
        roots.update(_dedupe_roots(observations(sessionId=sid, isRootObservation="true", fields="core,basic,metadata")))
    per = metrics([("totalCost", "sum"), ("inputTokens", "sum"), ("outputTokens", "sum"), ("count", "count")],
                  ["traceId", "name", "providedModelName"], [in_tickets, ("type", "=", "GENERATION", "string")], limit=1000)
    trace_cost = {r["traceId"]: r for r in metrics([("totalCost", "sum")], ["traceId"], [in_tickets], limit=1000)}

    # columns: every complete run (its implementation finished); a ticket with no complete run shows its latest
    # run that finished the analysis, so a half-done rerun never hides the full one
    runs: dict[tuple, dict] = {}
    for tid_, o in roots.items():
        md = o.get("metadata") or {}
        t, cfg, run_id = str(md.get("ticket")), md.get("config") or "baseline", md.get("run_id")
        if t not in tickets or not run_id:
            continue
        r = runs.setdefault((t, run_id), {"ticket": t, "run_id": run_id, "run_no": md.get("run_no"), "config": cfg,
                                          "models": md.get("models"), "traces": [], "start": None,
                                          "analysed": False, "implemented": False})
        r["traces"].append(tid_)
        done = md.get("status") == "completed"
        r["analysed"] = r["analysed"] or (done and md.get("phase") == "analysis")
        r["implemented"] = r["implemented"] or (done and md.get("phase") == "implementation")
        st = _t(o.get("startTime"))
        r["start"] = st if r["start"] is None else min(r["start"], st or r["start"])
    columns: dict[tuple, dict] = {}
    waste: dict[str, float] = {}
    for (t, run_id), r in runs.items():
        cost = sum((trace_cost.get(x) or {}).get("sum_totalCost") or 0 for x in r["traces"])
        failed_or_paused = [x for x in r["traces"] if ((roots[x].get("metadata") or {}).get("status")) in ("failed", "paused")]
        waste[t] = waste.get(t, 0.0) + sum((trace_cost.get(x) or {}).get("sum_totalCost") or 0 for x in failed_or_paused)
        r["cost_usd"] = cost
    for t in tickets:
        mine = [r for (tt, _), r in runs.items() if tt == t]
        full = [r for r in mine if r["implemented"]]
        pick = full or sorted([r for r in mine if r["analysed"]], key=lambda r: r["start"] or 0)[-1:]
        for r in pick:
            columns[(t, r["run_id"])] = {**r, "complete": r["implemented"]}
    cols = sorted(columns.values(), key=lambda c: (tickets.index(c["ticket"]), c["start"] or 0))
    for c in cols:
        c["key"] = f"#{c['ticket']} · run {c['run_no']}"
        c["tests"] = tests_for(c["run_id"]) if tests_for else None
        c["url"] = f"{base}/sessions/ticket-{c['ticket']}"

    # agent x column matrix (Langfuse numbers, grouped by the trace they belong to)
    col_of = {x: c["key"] for c in cols for x in c["traces"]}
    agents: dict[str, dict] = {}
    for r in per:
        k = col_of.get(r["traceId"])
        if not k or not r.get("name"):
            continue
        a = agents.setdefault(r["name"], {"agent": r["name"], "models": set(), "cells": {}, "col_models": {}})
        if r.get("providedModelName"):
            a["models"].add(r["providedModelName"])
            a["col_models"].setdefault(k, set()).add(r["providedModelName"])
        cell = a["cells"].setdefault(k, {"cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0, "calls": 0})
        cell["cost_usd"] += r.get("sum_totalCost") or 0
        cell["input_tokens"] += r.get("sum_inputTokens") or 0
        cell["output_tokens"] += r.get("sum_outputTokens") or 0
        cell["calls"] += r.get("count_count") or 0
    totals = {c["key"]: sum(a["cells"].get(c["key"], {}).get("cost_usd", 0) for a in agents.values()) for c in cols}
    ranks = {c["key"]: sorted(agents, key=lambda n: -agents[n]["cells"].get(c["key"], {}).get("cost_usd", 0)) for c in cols}
    # averages, shares and flags are about the CURRENT setup (the setup of the most recent run); every setup also
    # gets its own averages, for the before / after view
    latest = max(cols, key=lambda c: c["start"] or 0) if cols else None
    focus = latest["config"] if latest else None
    baseline_cols = [c["key"] for c in cols if c["config"] == focus]
    setups = []
    for cfg in dict.fromkeys(c["config"] for c in cols):
        keys = [c["key"] for c in cols if c["config"] == cfg]
        setups.append({"config": cfg, "columns": keys, "current": cfg == focus,
                       "avg_run_usd": sum(c["cost_usd"] for c in cols if c["config"] == cfg) / len(keys),
                       "models": next((c.get("models") for c in cols if c["config"] == cfg and c.get("models")), None),
                       "agents": {n: sum(a["cells"].get(k, {}).get("cost_usd", 0) for k in keys) / len(keys)
                                  for n, a in agents.items()}})
    rows = []
    for name, a in agents.items():
        cells = [a["cells"].get(k) for k in baseline_cols if a["cells"].get(k)]
        n = len(baseline_cols)
        avg_cost = sum(x["cost_usd"] for x in cells) / n if n else 0
        share = sum((a["cells"].get(k, {}).get("cost_usd", 0) / totals[k]) for k in baseline_cols if totals[k]) / n if n else 0
        calls = sum(x["calls"] for x in cells)
        per_call_in = (sum(x["input_tokens"] for x in cells) / calls) if calls else 0
        out_per_ticket = sum(x["output_tokens"] for x in cells) / n if n else 0
        calls_per_ticket = calls / n if n else 0
        flags = []
        if n and all(name in ranks[k][:3] for k in baseline_cols):
            flags.append("top3_in_every_ticket")
        if share >= 0.20:
            flags.append("big_share")
        reasons = []
        now_models = set().union(*[a["col_models"].get(k, set()) for k in baseline_cols]) if baseline_cols else set()
        if any(m and ("sonnet" in m or "opus" in m) for m in now_models):
            reasons.append("expensive_model")
        if per_call_in > READS_A_LOT:
            reasons.append("reads_a_lot")
        if out_per_ticket > WRITES_A_LOT:
            reasons.append("writes_a_lot")
        if calls_per_ticket > MANY_CALLS:
            reasons.append("many_calls")
        rows.append({"agent": name, "models": sorted(now_models or a["models"]), "cells": a["cells"], "avg_cost_usd": avg_cost,
                     "share": share, "input_tokens_per_call": per_call_in, "output_tokens_per_ticket": out_per_ticket,
                     "calls_per_ticket": calls_per_ticket, "flags": flags, "reasons": reasons,
                     "consistently_high": bool(flags)})
    rows.sort(key=lambda r: -r["avg_cost_usd"])
    return {"source": "langfuse", "tickets": tickets, "columns": [{k: v for k, v in c.items() if k not in ("traces", "analysed", "implemented")} for c in cols],
            "totals": totals, "agents": rows, "waste": waste, "baseline_columns": baseline_cols, "setups": setups,
            "current_config": focus,
            "rules": {**RULES, "reads_a_lot": f"more than {READS_A_LOT:,} input tokens per model call",
                      "writes_a_lot": f"more than {WRITES_A_LOT:,} output tokens per ticket",
                      "many_calls": f"more than {MANY_CALLS} model calls per ticket",
                      "expensive_model": "runs on Sonnet or Opus",
                      "waste": f"failed or paused sessions cost more than {int(WASTE_SHARE * 100)}% of the ticket"},
            "url": base, "cost_basis": "API-equivalent (runs use the Claude subscription)"}


# ── the MCP server's tool calls (environment "change-intelligence-mcp") ──────────
MCP_ENV = "change-intelligence-mcp"


def mcp_usage(recent: int = 15) -> dict:
    """How developers use the MCP tools: calls, failures and speed per tool, and the latest calls."""
    s = _cfg()
    base = _base(s)
    f = [("environment", "=", MCP_ENV, "string"), ("type", "=", "TOOL", "string")]
    totals = (metrics([("count", "count"), ("uniqueSessionIds", "uniq"), ("uniqueUserIds", "uniq")], [], f) or [{}])[0]
    per_tool = metrics([("count", "count"), ("latency", "avg"), ("latency", "p95")], ["name"], f)
    errors = {r["name"]: r["count_count"] for r in metrics([("count", "count")], ["name"], f + [("level", "=", "ERROR", "string")])}
    rows = _get("/api/public/v2/observations", {"environment": MCP_ENV, "type": "TOOL", "limit": recent, "page": 1,
                                                "fields": "core,basic,io"}).get("data", [])
    return {
        "url": base, "environment": MCP_ENV,
        "calls": totals.get("count_count") or 0,
        "sessions": totals.get("uniq_uniqueSessionIds") or 0,
        "users": totals.get("uniq_uniqueUserIds") or 0,
        "errors": sum(errors.values()),
        "tools": [{"name": r["name"], "calls": r.get("count_count") or 0, "errors": errors.get(r["name"], 0),
                   "avg_ms": round(r.get("avg_latency") or 0), "p95_ms": round(r.get("p95_latency") or 0)}
                  for r in per_tool if r.get("name")],
        "recent": [{"tool": r.get("name"), "at": r.get("startTime"), "user": r.get("userId"), "session": r.get("sessionId"),
                    "ms": round((r.get("latency") or 0) * 1000), "ok": r.get("level") != "ERROR",
                    "error": r.get("statusMessage") or None, "input": r.get("input"),
                    "url": f"{base}/traces/{r['traceId']}" if r.get("traceId") else None} for r in rows],
    }
