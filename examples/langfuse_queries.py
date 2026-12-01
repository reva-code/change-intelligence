#!/usr/bin/env python3
"""The Langfuse queries behind the Backstage cost pages, as a standalone script you can copy into any project.

Needs only Python 3.9+ (standard library) and a Langfuse project's API keys:

    export LANGFUSE_HOST=http://localhost:3100
    export LANGFUSE_PUBLIC_KEY=pk-lf-...
    export LANGFUSE_SECRET_KEY=sk-lf-...

    python langfuse_queries.py sessions                 # cost per session
    python langfuse_queries.py traces  ticket-14        # cost per trace inside one session
    python langfuse_queries.py agents  ticket-14        # cost per agent (generation name) inside one session
    python langfuse_queries.py models                   # cost per model, all sessions
    python langfuse_queries.py roots   ticket-14        # the traces of a session with name, time and metadata

Langfuse does the adding up: every query below asks Langfuse's metrics API to group and sum. To reuse it for
another project, change the FILTERS and DIMENSIONS (see the comments on each query); the rest stays the same.

APIs used (they work on Langfuse v4 "events_only" deployments, where the older /api/public/traces endpoints are off):
  GET /api/public/v2/metrics       ?query=<json>    aggregates (sum, count, uniq) grouped by dimensions
  GET /api/public/v2/observations  ?<filters>       raw observations (spans, generations, tools, events)
"""
from __future__ import annotations

import base64
import json
import os
import sys
import urllib.parse
import urllib.request

HOST = os.environ.get("LANGFUSE_HOST", "http://localhost:3100").rstrip("/")
AUTH = "Basic " + base64.b64encode(
    f"{os.environ.get('LANGFUSE_PUBLIC_KEY', '')}:{os.environ.get('LANGFUSE_SECRET_KEY', '')}".encode()).decode()

# The whole period to look at. Langfuse requires a time range on every metrics query.
FROM, TO = "2020-01-01T00:00:00Z", "2100-01-01T00:00:00Z"


def get(path: str, params: dict) -> dict:
    req = urllib.request.Request(f"{HOST}{path}?{urllib.parse.urlencode(params)}", headers={"Authorization": AUTH})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def metrics(query: dict) -> list[dict]:
    """POST-less metrics call: the query is JSON in the ?query= parameter. Rows come back as
    {<dimension fields>..., "<aggregation>_<measure>": value}, e.g. {"sessionId": "ticket-14", "sum_totalCost": 1.73}."""
    return get("/api/public/v2/metrics", {"query": json.dumps(query)}).get("data", [])


def base(**kw) -> dict:
    # view: "observations" (spans, generations, tools...). Measures you can use include totalCost, inputCost,
    # outputCost, totalTokens, inputTokens, outputTokens, latency, count, traceId (with "uniq" = number of traces).
    # Dimensions you can group by include sessionId, traceId, traceName, name, type, level, providedModelName,
    # userId, tags, environment, parentObservationId, isRootObservation.
    # Grouping by a high-cardinality field (sessionId, traceId, name...) needs config.row_limit and an orderBy desc.
    return {"view": "observations", "fromTimestamp": FROM, "toTimestamp": TO, **kw}


# ── the queries (each one is what a Backstage panel shows) ────────────────────────────────────────────────

def cost_per_session() -> list[dict]:
    # Backstage "Spending" tab: one row per session (= one ticket in our project).
    # Change for your project: nothing, if you set langfuse.session.id on your spans; filter with "filters" to
    # one environment or user (e.g. {"column": "environment", "operator": "=", "value": "prod", "type": "string"}).
    return metrics(base(
        metrics=[{"measure": "totalCost", "aggregation": "sum"}, {"measure": "totalTokens", "aggregation": "sum"},
                 {"measure": "traceId", "aggregation": "uniq"}],
        dimensions=[{"field": "sessionId"}],
        orderBy=[{"field": "sum_totalCost", "direction": "desc"}], config={"row_limit": 100}))


def cost_per_trace(session_id: str) -> list[dict]:
    # Backstage ticket page: one row per trace inside a session (in our project a trace = one agent session).
    return metrics(base(
        metrics=[{"measure": "totalCost", "aggregation": "sum"}, {"measure": "totalTokens", "aggregation": "sum"},
                 {"measure": "count", "aggregation": "count"}],
        dimensions=[{"field": "traceId"}],
        filters=[{"column": "sessionId", "operator": "=", "value": session_id, "type": "string"}],
        orderBy=[{"field": "sum_totalCost", "direction": "desc"}], config={"row_limit": 200}))


def cost_per_agent(session_id: str) -> list[dict]:
    # Backstage Insights / "cost per agent": we name every model call (generation) after the agent that made it,
    # so grouping generations by "name" gives cost per agent. Use your own naming, or group by "traceName" instead.
    # To compare several sessions at once use: {"column": "sessionId", "operator": "any of",
    #                                            "value": ["ticket-14", "ticket-15"], "type": "stringOptions"}
    return metrics(base(
        metrics=[{"measure": "totalCost", "aggregation": "sum"}, {"measure": "inputTokens", "aggregation": "sum"},
                 {"measure": "outputTokens", "aggregation": "sum"}, {"measure": "count", "aggregation": "count"}],
        dimensions=[{"field": "name"}, {"field": "providedModelName"}],
        filters=[{"column": "sessionId", "operator": "=", "value": session_id, "type": "string"},
                 {"column": "type", "operator": "=", "value": "GENERATION", "type": "string"}],
        orderBy=[{"field": "sum_totalCost", "direction": "desc"}], config={"row_limit": 100}))


def cost_per_model() -> list[dict]:
    # Backstage "Spending" tiles: cost per model across everything.
    return metrics(base(
        metrics=[{"measure": "totalCost", "aggregation": "sum"}],
        dimensions=[{"field": "providedModelName"}],
        filters=[{"column": "type", "operator": "=", "value": "GENERATION", "type": "string"}],
        orderBy=[{"field": "sum_totalCost", "direction": "desc"}], config={"row_limit": 50}))


def trace_roots(session_id: str) -> list[dict]:
    # Trace names, start/end times, status and metadata: the top observation of every trace in the session.
    # (The metrics API gives the numbers; this gives the labels.) Our traces carry metadata such as run_id,
    # agent, phase and status (completed / failed / paused) — put whatever your project needs there.
    rows = get("/api/public/v2/observations", {"sessionId": session_id, "isRootObservation": "true",
                                               "fields": "core,basic,metadata", "limit": 1000}).get("data", [])
    return [{"traceId": o["traceId"], "name": (o.get("metadata") or {}).get("attributes.langfuse.trace.name") or o.get("name"),
             "start": o.get("startTime"), "end": o.get("endTime"), "level": o.get("level"),
             "status": (o.get("metadata") or {}).get("status")} for o in rows]


if __name__ == "__main__":
    cmd, arg = (sys.argv[1] if len(sys.argv) > 1 else "sessions"), (sys.argv[2] if len(sys.argv) > 2 else None)
    fn = {"sessions": cost_per_session, "traces": cost_per_trace, "agents": cost_per_agent,
          "models": cost_per_model, "roots": trace_roots}.get(cmd)
    if fn is None or (cmd in ("traces", "agents", "roots") and not arg):
        sys.exit(__doc__)
    for row in (fn(arg) if arg else fn()):
        print(json.dumps(row, ensure_ascii=False))
