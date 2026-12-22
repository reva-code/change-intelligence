# Backstage plugin, graph and Langfuse queries

How the Change Intelligence pages are built into Backstage, how the code graph is drawn, and the Langfuse
queries behind the cost pages, written so they can be reused in another project.

- Backstage code: [reva-code/ax-backstage](https://github.com/reva-code/ax-backstage), branch `change-intelligence-plugins`
- Engine code (Python): this repo
- Standalone Langfuse queries: [`examples/langfuse_queries.py`](https://github.com/reva-code/change-intelligence/blob/main/examples/langfuse_queries.py)

---

## 1. The Backstage plugin

Two plugins, the usual Backstage split: a page in the browser and a small backend that sits in front of the engine.

```
Browser                         Backstage backend                      Engine (Python, :8790)
plugins/change-intel     ─────► plugins/change-intel-backend   ─────►  changeintel/api.py
React page /change-intel        /api/change-intel/*                    graph, runs, Langfuse queries
                                checks the signed-in user,             ├── SQLite: code graph, runs, events
                                validates input (zod),                 └── Langfuse: costs and traces
                                forwards to the engine
```

| Part | Where | What it does |
|---|---|---|
| Frontend plugin | `plugins/change-intel/src/plugin.tsx` | Backstage **new frontend system**: `createFrontendPlugin` + `PageBlueprint` (route `/change-intel`, nav item). The app picks it up because it is a dependency of `packages/app` and `app-config.yaml` has `app.packages: all`. |
| Page and tabs | `components/ChangeIntelPage.tsx` | Repository · Tickets · What if I change… · Spending · Insights; `?run=<id>` opens a run, `?ticket=<n>` a ticket page |
| Run view | `components/RunView.tsx` | graph, timeline, documents, plan, tests, risk, approval, implementation, Cost & steps |
| Graph | `components/ImpactGraph.tsx`, `ServiceMap.tsx`, `Fullscreen.tsx` | see section 2 |
| Cost pages | `components/CostPanels.tsx`, `InsightsPanel.tsx` | numbers from Langfuse, see section 3 |
| Data access | `src/api.ts` | `useResource(path)` / `useCiFetch()` call Backstage's `fetchApi` with `plugin://change-intel/<path>` URLs: Backstage resolves the backend plugin's address and adds the signed-in user's token |
| Backend plugin | `plugins/change-intel-backend/src/plugin.ts` | registered in `packages/backend/src/index.ts` with `backend.add(import('@internal/backstage-plugin-change-intel-backend'))` |
| Backend routes | `plugins/change-intel-backend/src/router.ts` | every route requires a signed-in user (`httpAuth.credentials(req, { allow: ['user'] })`); ids and bodies validated; actions are attributed to the signed-in user, never to a name in the request body |
| Engine client | `plugins/change-intel-backend/src/client.ts` | `fetch(changeIntel.serviceUrl + path)`; URL (and optional token) from `app-config.yaml`:<br>`changeIntel: { serviceUrl: http://localhost:8790 }` |

To add a page for your own data, the minimum is: a `PageBlueprint` in a frontend plugin, a backend router that
checks the user and calls your service, and `fetchApi` with a `plugin://<your-plugin-id>` URL in the page to reach the router.

---

## 2. The graph

### Where the graph comes from (engine)

The engine reads the target repository and builds a code graph: services, classes, methods, endpoints, tables,
tests and the links between them (calls, injects, HTTP calls between services, persists, tests…). It is stored in
SQLite and updated incrementally on each commit.

| Engine file | Role |
|---|---|
| `java_extract.py`, `project_extract.py` | read Java (tree-sitter), `pom.xml`, `application.yml`, SQL migrations |
| `graph_builder.py` | link the facts into nodes and edges, each edge with how it was derived and a confidence |
| `store.py` | SQLite (`data/changeintel.db`) |
| `pipeline.py` → `run_graph()` | the graph **for one ticket run**: the nodes the change touches, their impact level, planned vs actual changes |

Endpoints the page uses:

| Endpoint | Shape | Used by |
|---|---|---|
| `GET /runs/{id}/graph` | `{nodes: [{id, label, kind, module, status, level, parent, stage, url, …}], edges: [{id, source, target, kind, count, stage, on_path, planned}]}`; `status` is ticket / modified / new / impacted / test / considered / context | run view graph (impact of a ticket) |
| `GET /graph/neighborhood?id=` | same shape, around one node | "What if I change…" |
| `GET /repo` | services, endpoints, tests per module | service map |

### How it is drawn (Backstage)

`ImpactGraph.tsx` uses **[Cytoscape.js](https://js.cytoscape.org) 3.30.4** with the
**[cytoscape-dagre](https://github.com/cytoscape/cytoscape.js-dagre) 2.5.0** layout:

1. `buildElements(graph)` turns the engine's `{nodes, edges}` into Cytoscape elements: classes from each node's
   `status`, `kind` and impact `level` (they pick the colour), `parent` for nesting, and edge classes for the
   kind, the change path (`on_path`) and planned edges.
2. `graphStyle(theme)` builds the Cytoscape stylesheet from the Backstage theme (light/dark).
3. `cytoscape({ container, elements, style, layout: { name: 'dagre', rankDir: 'LR', … } })` lays it out left to right.
4. Search adds the classes `match` / `faded` to highlight a node and its neighbourhood.
5. "Replay" steps through the analysis stages (`STAGE_SEQUENCE`): every node and edge has a `stage`, and those from
   later stages stay hidden.
6. `Fullscreen.tsx` (`Expandable`) puts any graph in a full-screen dialog; `ServiceMap.tsx` draws the service-level map the same way.

The graph component only needs `{nodes, edges}`: any service that returns that shape can be drawn with it.

---

## 3. The Langfuse queries

### How the data gets into Langfuse

The engine sends every agent session to a self-hosted Langfuse as OpenTelemetry spans
(`POST /api/public/otel/v1/traces`, code in `changeintel/tracing.py`). The conventions that make the queries work:

| Langfuse field | Our value | Why it matters for the queries |
|---|---|---|
| `langfuse.session.id` | `ticket-14` | group everything for one work item |
| `langfuse.trace.name` (on every step) | `#14 · run 4 · coder` | label of a trace; filterable in the Tracing list |
| generation `name` | the agent: `coder`, `architect`, `code-reviewer`… | grouping generations by `name` = cost per agent |
| generation `cost_details.total` | cost of that model call | Langfuse sums these into every total |
| trace metadata | `run_id`, `run_no`, `agent`, `phase`, `status` (completed / failed / paused), `config` | labels and status on the ticket page |

### The queries (all totals are computed by Langfuse)

Both APIs below work on Langfuse v4 "events_only" deployments, where the older `/api/public/traces` and
`/api/public/sessions` endpoints are switched off. Authentication: HTTP Basic with the project's public and secret
key. The metrics query is JSON in the `query` parameter.

| Backstage panel | Query | Group by (`dimensions`) | Filter |
|---|---|---|---|
| Spending: cost per ticket | `sum(totalCost)`, `sum(totalTokens)`, `uniq(traceId)` | `sessionId` | – |
| Spending: cost per model | `sum(totalCost)` | `providedModelName` | `type = GENERATION` |
| Ticket page: total | `sum(totalCost)`, `uniq(traceId)` | – | `sessionId = ticket-14` |
| Ticket page: one row per trace | `sum(totalCost)`, `sum(totalTokens)`, `count` | `traceId` | `sessionId = ticket-14` |
| Ticket page: trace names, status, times | observations API, `isRootObservation=true` | – | `sessionId = ticket-14` |
| Trace detail: cost per agent | `sum(totalCost)`, `sum(inputTokens)`, `sum(outputTokens)`, `count` | `name`, `providedModelName` | `traceId = …`, `type = GENERATION` |
| Run total | `sum(totalCost)` | – | `traceId any of [ids of the run's traces]` |
| Insights: agent × ticket | `sum(totalCost)`, tokens, `count` | `traceId`, `name`, `providedModelName` | `sessionId any of [ticket-14, ticket-15, …]`, `type = GENERATION` |

Example: cost per trace inside one ticket.

```bash
curl -s -u "$LANGFUSE_PUBLIC_KEY:$LANGFUSE_SECRET_KEY" -G "$LANGFUSE_HOST/api/public/v2/metrics" \
  --data-urlencode 'query={
    "view": "observations",
    "fromTimestamp": "2020-01-01T00:00:00Z", "toTimestamp": "2100-01-01T00:00:00Z",
    "metrics":    [{"measure": "totalCost", "aggregation": "sum"}],
    "dimensions": [{"field": "traceId"}],
    "filters":    [{"column": "sessionId", "operator": "=", "value": "ticket-14", "type": "string"}],
    "orderBy":    [{"field": "sum_totalCost", "direction": "desc"}],
    "config":     {"row_limit": 200}
  }'
# → {"data": [{"traceId": "…", "sum_totalCost": 0.91}, …]}
```

In the engine these queries live in `changeintel/langfuse_read.py` (`overview`, `session`, `trace`, `compare`),
exposed as `GET /langfuse/overview`, `/langfuse/sessions/{ticket}`, `/langfuse/traces/{id}` and `/insights`.

### Reusing them in another project

[`examples/langfuse_queries.py`](https://github.com/reva-code/change-intelligence/blob/main/examples/langfuse_queries.py) has each query as a plain function with
comments, standard library only:

```bash
export LANGFUSE_HOST=https://your-langfuse  LANGFUSE_PUBLIC_KEY=pk-lf-…  LANGFUSE_SECRET_KEY=sk-lf-…
python examples/langfuse_queries.py sessions              # cost per session
python examples/langfuse_queries.py traces  <session-id>  # cost per trace in a session
python examples/langfuse_queries.py agents  <session-id>  # cost per generation name (agent) in a session
python examples/langfuse_queries.py models                # cost per model
python examples/langfuse_queries.py roots   <session-id>  # trace names, times, status
```

What to change for another project:

- **Grouping:** set `dimensions` to what your project calls things: `sessionId`, `traceName`, `name`, `userId`,
  `tags`, `environment`, `providedModelName`.
- **Filtering:** each filter is `{column, operator, value, type}`.
  - One value: `"operator": "="` with `"type": "string"`.
  - Several values: `"operator": "any of"` with `"type": "stringOptions"` and a list as the value.
- **Measures:** `totalCost`, `inputCost`, `outputCost`, `totalTokens`, `inputTokens`, `outputTokens`, `latency`,
  `count`, and `traceId` with `uniq` for the number of traces.

Things that are easy to trip over:

- **Every metrics query needs `fromTimestamp` and `toTimestamp`.**
- **Grouping by a high-cardinality field needs `config.row_limit` and an `orderBy` … `desc`.** These fields include `sessionId`, `traceId` and `name`.
- **Re-sending an observation with the same id adds a row until Langfuse merges it.** Totals can be temporarily too high, so send each observation once and resend only what changed. `tracing.py` keeps a "sent" log for this.
- **Langfuse drops non-generation spans that carry a model name.** Put the model in metadata for agent and tool spans.
- **Set trace-level attributes on every span, not only the root.** These are `langfuse.trace.name` and tags. Then the Tracing list can show and filter the trace name for every step.
