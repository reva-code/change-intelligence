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
  stages.py         LLM stage prompts, JSON schemas, validators (unknown node ids are dropped and logged)
  pipeline.py       orchestration, timeline events, approval gate, run graph for the UI
  llm.py            `claude -p --json-schema --tools ""` (Claude subscription, no API key)
```

## What is deterministic and what is the LLM

| Stage | How |
|---|---|
| Ticket ingest | Azure DevOps REST |
| Requirements, business → code vocabulary | LLM (structured output) |
| Candidate retrieval | graph search (TF-IDF over identifiers, endpoint paths, enum constants) |
| Seeds: what changes, what is new | LLM picks from candidates; validated against the graph |
| Impact, affected tests, missing tests | graph traversal |
| Implementation plan | LLM; files and nodes validated, edits outside the impact set flagged |
| Test plan | test intelligence from the graph + LLM; must extend existing test classes/patterns |
| Risk | deterministic factors |
| Approval | human, recorded with the Backstage user identity |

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
uv pip install --python .venv/bin/python fastapi 'uvicorn[standard]' tree-sitter tree-sitter-java pyyaml pydantic httpx pytest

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

Env: `CI_DATA_DIR`, `CI_REPO_URL`, `CI_REPO_BRANCH`, `CI_LLM_MODEL` (default `sonnet`), `CI_SERVICE_TOKEN`
(shared with `changeIntel.serviceToken` in app-config), `CI_BOARDS=azure|fixture`.

## Tests

```bash
.venv/bin/python -m pytest -q                                            # engine, on a synthetic 2-service Spring repo
cd ../ax-backstage/plugins/change-intel-backend && yarn backstage-cli package test --watchAll=false
cd ../change-intel && yarn backstage-cli package test --watchAll=false
```

## Phase 2 (not built yet)

Implementation on a branch/worktree behind the second gate, test execution compared with the recorded
baseline (`testrunner.compare`), failure analysis and repair loop, PR creation, work-item update.
