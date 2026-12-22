# Change Intelligence

Ticket → code graph → impact → plan → test plan → risk → human approval, shown in Backstage.
Built around [reva-code/subscription-engine](https://github.com/reva-code/subscription-engine)
(Java 17 / Spring Boot 3.3, Maven multi-module, TMF Open APIs).

```
Backstage (ax-backstage :3000)
  plugins/change-intel           Repository · Tickets · What-if · Run view (graph, timeline, plan, tests, risk, approval)
  plugins/change-intel-backend   /api/change-intel: user auth, validation, auditor, approvals attributed to the user
        │
        ▼
Change Intelligence service (this repo, :8790)
  github.py         clone/fetch, diffs, history, blob links
  azure.py          Azure DevOps Boards REST 7.1 (PAT or az CLI token); fixture boards for tests
  java_extract.py   tree-sitter Java facts per file (types, calls, constants, request paths)
  project_extract   pom.xml, application*.yml/properties, Flyway SQL, GitHub Actions, README tables
  graph_builder.py  linker: DI, CALLS, endpoints, HTTP via config ports, JPA, events, tests vs mocks
  indexer.py        incremental: parse only changed blobs, write only the node/edge delta per snapshot
  store.py          SQLite: graph, fact cache, snapshot change log, runs, events, approvals, baselines
  impact.py         deterministic traversal with per-edge weights; every result carries its path
  risk.py           explainable score; every point is attributed to a factor with evidence
  testrunner.py     Maven + Surefire, baseline per commit, new vs pre-existing failures
  retrieval.py      deterministic search + bounded context for the LLM
  stages.py         schemas + validators for what agents record (unknown node ids are dropped and reported)
  pipeline.py       orchestration, timeline events, approval gate, run graph for the UI
  agentic/          Claude Agent SDK team: agents, skills wiring, tools, hooks, runner, documents
  transcripts.py    reads the SDK's own session transcripts (every turn, tool call, subagent, token and cost)
  tracing.py        per-ticket traces in Langfuse + the cost/steps breakdown Backstage shows
```

## The AI: a BMAD-style agent team (Claude Agent SDK)

The analysis and the build are done by a team of agents run with the Claude Agent SDK on the user's own Claude
Code login (no API key). Each role hands a document to the next; an adversarial reviewer sits between stages.

| Step | Role | Model | Document |
|---|---|---|---|
| 1 | Validation agent: is the ticket clear? Blocking questions pause the run until answered in Backstage | Haiku | `validation.md` |
| 2 | Analyst: acceptance contract C1..Cn, business term → code mapping | Haiku | `functional-spec.md` |
| 3 | Architect: scope, impact (engine tools), ordered plan traced to C1..Cn | Haiku | `technical-design.md` |
| 4 | QA: test strategy per contract item, in existing test classes | Haiku | `test-strategy.md` |
| ⇄ | Reviewer after 2, 3 and 4: APPROVED / REJECTED, max 2 rounds | Haiku | review rounds on each document |
| gate | Human approval | | |
| 5 | Coder: implements on the branch with scope-guarded tools | Haiku | the diff |
| 6 | Code Reviewer: reads the real diff, checks C1..Cn; rejected → coder fixes (same session), max 2 rounds | Sonnet | `code-review.md` |
| 7 | Debug loop: tests vs the fingerprinted baseline, ≤ 2 repairs | Haiku | `test-report.md` |
| gate | Human clicks "Create pull request" | | |

- **Orchestrator** (Haiku) follows the `bmad-workflow` skill and delegates to foreground subagents.
- **Agents** (`agents/*.md`, one file per role: model, tools, skills, instructions) and **skills**
  (`skills/*/SKILL.md`, each role's playbook; `.claude/skills` is a link to it, which is where the SDK looks); only this project's settings load
  (`setting_sources=["project"]`, `strict_mcp_config=True`: no personal MCP servers or connectors).
- **Tools** are in-process MCP tools over the deterministic engine (`changeintel/agentic/*_tools.py`); `record_*`
  tools validate against the code graph and render the documents. Built-in Bash/Read/Edit/Write/Web are off.
- **Hooks** (`changeintel/agentic/hooks.py`): no code-changing tool before approval or in reviews; the scope guard
  denies out-of-scope edits before they run; every subagent hand-off goes to the timeline.
- **Limits**: the run's LiteLLM budget (see below) and turn caps; a Claude usage limit or a used-up LiteLLM budget
  pauses the run (`paused_limit`) and "Resume" continues the same session. Early-stopping agents are nudged (≤ 2) to finish the workflow.
- **Deterministic in code**: code graph, retrieval, impact, test intelligence, risk, baselines and failure
  classification, branch/worktree, graph diff and planned-vs-actual, PR and Azure publishing.

## Models and budgets: the LiteLLM Admin UI

Which model each agent uses and how much a run may spend are decided in LiteLLM (http://localhost:4000/ui, the proxy
shared with Agent Factory: `../agent-factory/litellm-proxy/start.sh`). The engine only reads them.

| You want to | In the LiteLLM UI |
|---|---|
| change an agent's model | **Models** → `ci-<agent>` (e.g. `ci-coder`) → point it at another model; the next session uses it |
| change the budget every new run gets | **Budgets** → `ci-ticket-run` → max budget (default $2.60 = the old $1.00 analysis + $1.60 Phase 2) |
| give one run more | **Virtual Keys** → `ticket-<n> · <run id>` → max budget, then **Resume** in Backstage |
| limit models / set a cap for everything | **Teams** → `change-intelligence` |
| see spending | **Usage** / **Logs** (filter by team or key) |

- Agent files name a LiteLLM model (`model: ci-coder`); `fallback_model` is used only with `CI_LLM_GATEWAY=off`.
- Every run gets one virtual key (team `change-intelligence`, budget `ci-ticket-run`, ticket and run id in its
  metadata), used by all its sessions: analysis, coder, code review, repairs, resumes. Its secret is kept in
  `data/llm_gateway_keys.json` (0600), not in the run. The key is blocked when the run is rejected or its PR is opened.
- Still the Claude subscription: Claude Code sends its login, LiteLLM forwards it to Anthropic; the virtual key
  (`x-litellm-api-key`) only decides access and budget. No API key anywhere.
- Over budget, LiteLLM refuses the call (`422 Budget has been exceeded`): the analysis pauses (`paused_limit`, with
  where to raise it), Phase 2 stops the agent and derives progress from the diff, like the old caps.
- Cost per session comes from LiteLLM's spend logs (they carry the Claude session id) and is what Langfuse gets.
  Claude Code can't price LiteLLM's model names and over-reports (40× on a test call).
- A model changed in the UI changes the run's setup id (`agent_config` includes what each `ci-*` resolves to), so
  Insights shows it as a new column.
- `python -m changeintel gateway-setup` creates the models, budget and team when missing (never changes existing
  ones); `gateway-status` prints what each agent resolves to. API: `GET /llm-gateway`, `GET /runs/{id}/budget`.
- Master key: `LITELLM_MASTER_KEY` in `~/.ax-demo-secrets/litellm.env` (or env). Off: `CI_LLM_GATEWAY=off`.
  LiteLLM Enterprise features (key tags, tag budgets) are not used.

## MCP: ask the engine from Claude Code or an IDE (read-only)

`python -m changeintel mcp` is an MCP server (stdio) over the running engine, so a developer's own Claude Code can
ask what the graph knows before changing code. It is read-only: it never starts runs, approves, edits code or
changes models and budgets (those stay in the LiteLLM UI).

| Tool | Answers |
|---|---|
| `semantic_search` | search by meaning across code, ticket runs, the Backstage catalog and TechDocs; each hit has a `ref` to cite |
| `catalog_entity` | one Backstage catalog entity: owner, system, links, where its code and docs are, relations |
| `find_code` | search classes, methods, endpoints, tables, events, tests by name or words |
| `code_details` | where it is (GitHub link), what it uses and what uses it, test coverage, recent commits |
| `what_breaks` | impact of a change (`modify`, `behavior`, `signature`, `remove`, `schema`, `add`): ranked components with the path that links each, services, endpoints, tables, events, tests to update / re-run / missing |
| `tests_covering` | the tests that cover a method or class (direct, via endpoint, indirect, mocked only) |
| `repo_overview` | services with coverage and baseline tests, service-to-service calls, contract warnings |
| `list_runs`, `run_summary`, `run_document` | what a ticket's run decided: contract, plan, test plan, risk, open review issues, documents |

Code can be named as a developer would: `ProductService` (the class), `ProductService.pauseProduct`, or
`pauseProduct` (if it is in two classes, the tool lists both). Add it to Claude Code (all projects):

```bash
claude mcp add --scope user change-intel --env PYTHONPATH=$PWD --env CI_URL=http://127.0.0.1:8790 \
  -- $PWD/.venv/bin/python -m changeintel mcp          # CI_SERVICE_TOKEN too, if the engine uses one
```

The engine must be running (`python -m changeintel serve`). The engine's own agents do not see this server
(`strict_mcp_config`); they keep their in-process tools.

## Semantic search and the AI Assistant (Backstage "AI Assistant" page)

**Semantic search** finds things by meaning rather than exact words ("stop customers pausing too often" finds
`ProductService.pauseProduct` and ticket 14's run). It covers four sources: the code graph, ticket runs, the
Backstage catalog and TechDocs sections. The embedding model runs locally (fastembed, `BAAI/bge-small-en-v1.5`,
about 65 MB, downloaded once into `data/models`), so it costs nothing and needs no API key. Vectors are cached
by text in `data/semantic_cache.npz`, so a refresh only embeds what changed. The index is built when the engine
starts, again after `/index`, and every 15 minutes (`CI_SEMANTIC_REFRESH_S`). `CI_SEMANTIC=off` turns it off.
The catalog is read with a Backstage static token that may only read the catalog (`CI_BACKSTAGE_TOKEN`, or
`~/.ax-demo-secrets/backstage-engine.env`, which `scripts/start-backstage.sh` in ax-backstage creates). Without the
token, the catalog is skipped. TechDocs search indexes are read from the folder Backstage's local publisher writes
them to (`CI_TECHDOCS_DIR`). The TechDocs API, like Backstage's mcp-actions, asks the catalog on the caller's
behalf, and Backstage does not pass a restricted token on.

`GET /semantic/search?q=&k=&sources=code,run,catalog,doc` · `GET /semantic/status` · `POST /semantic/refresh` ·
`GET /catalog/entity?ref=component:default/<name>`

**The AI Assistant** (`POST /assistant/ask`) answers a question with clickable sources:

1. Semantic search runs first, and its best hits go into the prompt.
2. A short Claude session may look further, using at most 6 read-only tool calls from this engine's MCP server
   (stdio), `catalog_entity` included. Built-in tools and anything else are denied by a PreToolUse hook. Backstage's
   own mcp-actions is not used: it would need a token that could also register entities.
3. The model cites `[[ref]]`. The engine turns each ref into a link to the GitHub line, the run, the catalog
   page or the TechDocs page. A ref that points at nothing, or a URL no tool returned, becomes plain text.

Each question gets its own LiteLLM key on the model `ci-assistant`, limited by the budget `ci-assistant-question`
($0.25 by default; change it in the UI). The key is blocked once the answer is written. Follow-up questions send
the conversation along.

**History**: after each answered question, the conversation is saved for the person who asked: the question, and
the answer with its sources and steps (`assistant_conversations` in the engine's SQLite). Only they can list, reopen
or delete it, through `GET /assistant/conversations?user=`, `GET` and `DELETE /assistant/conversations/{id}?user=`.
The Backstage backend passes the signed-in user. Conversations not touched for 30 days are deleted
(`CI_ASSISTANT_HISTORY_DAYS`). Failed answers are not kept, and reopening a conversation does not call Claude. Each question is one Langfuse trace (environment
`change-intelligence-assistant`) with its tool calls. The MCP server's own traces join the same session.

## Observability: Langfuse, per ticket

Every run is traced to the self-hosted Langfuse on http://localhost:3100 (shared with Agent Factory, its own
project "Change Intelligence"). Keys: `~/.ax-demo-secrets/langfuse-change-intel.env` (or `LANGFUSE_*` env vars).

- **Session `ticket-<n>`** groups everything ever done for a work item. Inside it, **one trace per agent session**,
  named by ticket number and the ticket's run number: `#14 · run 4 · orchestrator`, `#14 · run 4 · coder`,
  `#14 · run 4 · code-reviewer` (plus one per model call made before transcripts were kept: `… · plan (claude CLI)`).
  Each trace is tagged `status:completed|failed|paused|running` (failed = ERROR, paused = WARNING). The engine's own
  steps and the human actions are not traced (they stay in the run's timeline in Backstage).
- Inside an agent trace: its subagents, every model turn (named after the agent; full input/output, tokens, cost)
  and every tool call.
- **Langfuse does the adding up.** The engine sends each model call's cost only; session, trace, run, model and
  agent totals come from Langfuse's metrics API (`changeintel/langfuse_read.py`), and that is what Backstage shows.
- Built from what the engine keeps plus the SDK's transcripts (`~/.claude/projects/<this dir>/<session>.jsonl`),
  so old runs are back-filled the same way: `python -m changeintel export-traces [--run ID] [--force]`.
  While the service runs, each run is re-sent a few seconds after its timeline moves; only new or changed
  observations are sent. Tracing never blocks a run. Secrets are masked; `CI_LANGFUSE=off` disables it.
- Cost is **API-equivalent** (runs use the Claude subscription): Claude Code's own per-model cost, shared over the
  turns by tokens, so it always adds up to what Claude Code reported. Runs made with the earlier claude CLI pipeline
  have cost, model and result per call, without turn-level detail.
- Backstage (numbers from Langfuse): main page → **Spending** (total, by model, per ticket) → **ticket page** (session
  total, every trace with status and cost; expand a trace for cost per agent and its steps); run view → **Cost & steps**
  (the same, for that run). API: `GET /langfuse/overview`, `GET /langfuse/sessions/{ticket}[?run_id=]`,
  `GET /langfuse/traces/{id}`; `POST /observability/export`. CLI (engine's own figures): `python -m changeintel costs`.

## Dashboards: Grafana

Five dashboards in the Grafana folder **Change Intelligence** (http://127.0.0.1:3001; anyone on this Mac can view,
admin password in `~/.ax-demo-secrets/grafana.env`):

| Dashboard | Shows | Data from |
|---|---|---|
| LLM spend & budgets | spend, calls, tokens, failures per day / agent / real model / run; each run's budget used | LiteLLM's Postgres |
| Pipeline health | runs by state, time per stage, approval decisions, PRs | engine `/reporting/*` |
| Code quality & tests | tests before vs after, new failures, regressions, code review rounds, planned vs actual, risk | engine `/reporting/*` |
| Services | engine, LiteLLM, Backstage, Langfuse up/down and response time; a table of each service's port and localhost link; engine API rate, latency, errors | Prometheus |
| Logs | search every service's logs (pick services, type text or a regex); log lines and errors per service | Loki |

- Start: `observability/start.sh` (needs LiteLLM's database container running). It creates the secrets file on first
  run, a **read-only** LiteLLM login (`grafana_ro`) that can only see cost and timing columns (never prompts,
  responses or key secrets), then `docker compose up` for Grafana, Prometheus, the blackbox exporter, Loki and Alloy.
  Stop: `docker compose -f observability/docker-compose.yml down`.
  After Colima restarts, run `./start.sh` again: containers that Docker restarts on its own can come back before
  the Mac's folders are shared, and Grafana then sees an empty dashboards folder (it keeps showing the last
  dashboards it loaded, but no changes). `start.sh` recreates them with the folders mounted.
- Logs: **Alloy** collects them and **Loki** stores them for 14 days (Explore → Loki for ad-hoc LogQL, e.g.
  `{service="engine"} |= "Traceback"`). It reads the Docker logs of the langfuse, litellm-proxy and ci-observability
  containers, and files in `~/Library/Logs/change-intelligence/` (label `service` = file name without `.log`). So start
  the services on the Mac with their output going there:
  `python -m changeintel serve >> ~/Library/Logs/change-intelligence/engine.log 2>&1`, likewise `litellm.log`
  (agent-factory/litellm-proxy/start.sh) and `backstage.log` (`yarn start`); the relay's log is picked up as is.
  Health checks and `/metrics` scrapes are dropped, and keys, bearer tokens, passwords and database URL passwords
  are masked as `***` before anything is stored.
- Grafana runs in Docker and reaches the engine through `host.docker.internal`. It does not open the engine's SQLite
  file; the engine serves flat JSON rows: `GET /reporting/runs[?implemented=true]`, `/reporting/summary`,
  `/reporting/stages`, `/reporting/stage-summary`, `/reporting/approvals` (all read-only, same service token).
- `GET /metrics` is the engine's Prometheus endpoint: API requests and latency by route, runs per state, code index
  age. Prometheus also probes every service's health URL through the blackbox exporter.
- Dashboards are generated: edit `observability/build_dashboards.py`, then run it (a test fails if the JSON is
  stale). Backstage links to them from the page header, the Spending tab and each run's budget panel
  (`GET /dashboards`; set `CI_GRAFANA_URL` if Grafana is not on :3001).
- `localhost` in Safari, and the Backstage UI probe: macOS sends `localhost` to IPv6 (::1) first, while LiteLLM, the
  engine and the Docker-published ports listen on IPv4 only, and the Backstage dev server on IPv6 only.
  `observability/localhost_relay.py` relays the missing family on loopback (::1 -> 127.0.0.1 for :4000 :8790 :3001
  :3100 :9090; 127.0.0.1 -> ::1 for :3000). Run it at login with `observability/install_localhost_relay.sh`
  (`--uninstall` removes it), or just `python3 observability/localhost_relay.py`. The probe of the Backstage UI uses
  the blackbox module `http_2xx_localhost` (sends `Host: localhost:3000`; the dev server refuses other hosts).

## Insights: what is consistently expensive, and what to change

Backstage → **Insights** compares tickets (default #14 vs #15) agent by agent with Langfuse's numbers (cost, calls,
input/output tokens), plus each run's test results from the engine. Rules (`changeintel/insights.py`, no AI):
consistently high = top 3 in every compared ticket or ≥ 20% of the cost; reasons = expensive model, reads a lot
(> 30k input tokens per call), writes a lot (> 50k output tokens per ticket), many calls (> 25 per ticket), waste
(failed/paused > 5%). Each reason becomes a suggestion; **nothing changes until a human says yes** (recorded in
`data/insights.json` with who said it). After a change the tickets are re-run; every run records its setup
(`agent_config`: models + fingerprint of `agents/` and `skills/`, tag `config:cfg-…` in Langfuse), so the new
setup appears as its own column. A change stays only if the cost drops and **tests do not get worse**.
Langfuse dashboards: "Ticket cost" (one ticket) and "Compare tickets" (#14 vs #15).

## Cost report (standalone HTML)

`python -m changeintel report [--tickets 14,15,16,17,18] [--out reports/agent-cost-report.html]` writes one
self-contained page (Chart.js embedded, works offline) from Langfuse's numbers: cost of every run, cost per run by
agent, each agent before/after, tokens read and written per agent, total per ticket (incl. failed/paused) and
tickets run twice. Every graph has a plain-words "what it shows / what to notice" caption. `reports/` is git-ignored.

## Graph model

Nodes: repository, module, package, file, class, test, method, test_method, endpoint, table, event,
config, external, dependency, ci, commit (+ ticket and planned `new:` nodes per run).

Edges (each with `derivation` and `confidence`): CONTAINS, IMPORTS, EXTENDS, IMPLEMENTS, INJECTS, USES_TYPE,
CALLS, RETURNS, ACCEPTS, EXPOSES, HTTP_CALLS, CALLS_SERVICE, READS_CONFIG, POINTS_TO, PERSISTS, MAPS_TO,
RELATES_TO, DEFINES, ALTERS, PUBLISHES, LISTENS_TO, DELIVERED_TO, INTEGRATES_WITH, TESTS, MOCKS, DEPENDS_ON,
MODIFIES, AFFECTS.

Why SQLite and not Neo4j: the subscription-engine graph is ~4.7k nodes / ~8.5k edges. Traversal runs on an
in-memory adjacency index in milliseconds; a graph server adds operations without adding capability. The
schema moves to Postgres unchanged if multi-repo scale needs it.

Known limits of the static analysis: calls through reflection, generics-heavy code and chained calls on
unresolved return types are not linked (or are marked `name-heuristic` with low confidence). Webhook
subscribers are registered at runtime and appear as one external node.

## Run

```bash
uv venv --python 3.12 --managed-python .venv
uv pip install --python .venv/bin/python fastapi 'uvicorn[standard]' tree-sitter tree-sitter-java pyyaml pydantic httpx pytest \
  claude-agent-sdk mcp numpy fastembed

.venv/bin/python -m changeintel index                     # clone + build/update the graph
.venv/bin/python -m changeintel baseline product-inventory-service product-usage-service communication-service
.venv/bin/python -m changeintel impact "ProductStatusMachine#validate" --change behavior
.venv/bin/python -m changeintel catalog ../ax-backstage/catalog/subscription-engine.yaml

# Azure DevOps: AZURE_DEVOPS_PAT=... or `az login` (token for resource 499b84ac-1321-427f-aa17-267ca6975798)
AZURE_DEVOPS_ORG=https://dev.azure.com/<org> AZURE_DEVOPS_PROJECT=<project> .venv/bin/python -m changeintel create-demo-ticket
AZURE_DEVOPS_ORG=... AZURE_DEVOPS_PROJECT=... .venv/bin/python -m changeintel serve      # :8790
CI_BOARDS=fixture .venv/bin/python -m changeintel serve                                   # offline, fixtures/work_items.json

cd ../ax-backstage && yarn start                                                          # http://localhost:3000/change-intel
```

Env: `CI_DATA_DIR`, `CI_REPO_URL`, `CI_REPO_BRANCH`, `CI_SERVICE_TOKEN`
(shared with `changeIntel.serviceToken` in app-config), `CI_BOARDS=azure|fixture`.

## Tests

```bash
.venv/bin/python -m pytest -q                                            # engine, on a synthetic 2-service Spring repo
cd ../ax-backstage/plugins/change-intel-backend && yarn backstage-cli package test --watchAll=false
cd ../change-intel && yarn backstage-cli package test --watchAll=false
```

