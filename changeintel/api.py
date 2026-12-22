"""HTTP API for the Change Intelligence service (consumed by the Backstage backend plugin)."""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel

from .azure import AzureAuthError, AzureBoards, FixtureBoards
from .github import GitHubRepo
from .impact import Seed, analyze, coverage, _testable
from .implement import Implementation
from .indexer import Indexer
from .agentic.runner import SdkRunner
from .pipeline import Pipeline, run_graph
from .retrieval import Index
from .store import Store
from .testrunner import run_module_tests


class Settings:
    def __init__(self):
        root = Path(__file__).resolve().parent.parent
        self.data = Path(os.environ.get("CI_DATA_DIR", root / "data"))
        self.repo_url = os.environ.get("CI_REPO_URL", "https://github.com/reva-code/subscription-engine")
        self.branch = os.environ.get("CI_REPO_BRANCH", "main")
        self.ado_org = os.environ.get("AZURE_DEVOPS_ORG", "https://dev.azure.com/neha229303374")
        self.ado_project = os.environ.get("AZURE_DEVOPS_PROJECT", "subscription-engine")
        self.boards = os.environ.get("CI_BOARDS", "azure")
        self.fixture = Path(os.environ.get("CI_BOARDS_FIXTURE", root / "fixtures" / "work_items.json"))
        self.token = os.environ.get("CI_SERVICE_TOKEN")


class Context:
    def __init__(self, s: Settings, llm=None, boards=None):
        self.s = s
        self.store = Store(s.data / "changeintel.db")
        self.repo = GitHubRepo(s.repo_url, s.data / "repos", s.branch)
        self.indexer = Indexer(self.store, self.repo)
        self.boards = boards or (FixtureBoards(s.fixture) if s.boards == "fixture" else AzureBoards(s.ado_org, s.ado_project))
        self.pipeline = Pipeline(self.store, llm or SdkRunner(), self.boards, self.repo.path, self.repo.slug,
                                 blob_url=self.blob)
        from .publish import Publisher
        self.implementation = Implementation(self.store, self.repo.path, s.data / "worktrees", indexer=self.indexer,
                                             publisher=Publisher(self.repo.slug, s.branch), boards=self.boards,
                                             repo_url=self.repo.url)
        from .ci_status import ci_status
        self.pipeline.ci_status_fn = lambda sha: ci_status(self.store, self.repo.slug, sha)
        self.implementation.ci_status_fn = self.pipeline.ci_status_fn
        self.baseline_jobs: dict[str, str] = {}
        from . import llm_gateway         # models and per-run budgets are decided in the LiteLLM Admin UI
        try:
            self.gateway = llm_gateway.get(s.data)
        except llm_gateway.GatewayError as e:   # reported by /llm-gateway; runs fail with the same message
            self.gateway, self.gateway_error = None, str(e)
        self._index_lock = threading.Lock()
        self._search: tuple[int, Index] | None = None

    def blob(self, path, line=None):
        return self.repo.blob_url(path, (self.store.latest_snapshot(self.repo.slug) or {}).get("commit_sha"), line)

    def search_index(self) -> Index:
        g = self.store.load_graph()
        if self._search is None or self._search[0] != id(g):
            self._search = (id(g), Index(g))
        return self._search[1]


class SeedIn(BaseModel):
    node_id: str
    change: str = "modify"


class ImpactIn(BaseModel):
    seeds: list[SeedIn]


class DecisionIn(BaseModel):
    gate: str = "analysis"
    decision: str
    comment: str | None = None
    actor: str | None = None
    post_to_ticket: bool = False


class AnswersIn(BaseModel):
    answers: dict[str, str]
    actor: str | None = None


class ImplementIn(BaseModel):
    actor: str | None = None


class ContinueIn(BaseModel):
    actor: str | None = None
    instructions: str


class BaselineIn(BaseModel):
    modules: list[str]


class AskIn(BaseModel):
    question: str
    history: list[dict] = []            # earlier turns of this conversation: [{role: user|assistant, content}]
    user: str = "unknown"               # who asks (the signed-in Backstage user); for traces and the key alias
    conversation: str | None = None     # groups the questions of one conversation into one Langfuse session


class IndexIn(BaseModel):
    force_full: bool = False
    sync: bool = True


def create_app(ctx: Context | None = None) -> FastAPI:
    ctx = ctx or Context(Settings())
    app = FastAPI(title="Change Intelligence", version="0.1.0")
    app.state.ctx = ctx
    from . import tracing
    if tracing.settings() is not None and not getattr(ctx, "exporter", None):
        ctx.exporter = tracing.LiveExporter(ctx.store)       # every timeline event -> the run is re-sent to Langfuse
        ctx.store.listeners.append(ctx.exporter.notify)

    def auth(x_ci_token: str | None = Header(default=None)):
        if ctx.s.token and x_ci_token != ctx.s.token:
            raise HTTPException(401, "bad service token")

    # semantic search (for the AI Assistant): built in the background so start-up stays fast
    if getattr(ctx, "semantic", None) is None:
        from .semantic import SemanticService
        ctx.semantic = SemanticService(ctx)
        ctx.semantic.auto = os.environ.get("CI_SEMANTIC", "on").lower() not in ("off", "0", "false")
        if ctx.semantic.auto:
            ctx.semantic.start(every_s=float(os.environ.get("CI_SEMANTIC_REFRESH_S", "900")))

    # ── dashboards (Grafana): Prometheus metrics and flat read-only rows ──
    from . import metrics as metrics_mod, reporting
    http_metrics = metrics_mod.HttpMetrics()
    app.state.http_metrics = http_metrics

    @app.middleware("http")
    async def count_requests(request, call_next):
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            route = request.scope.get("route")
            path = getattr(route, "path", None) or "unmatched"
            if path != "/metrics":
                http_metrics.observe(request.method, path, status, time.perf_counter() - start)

    @app.get("/metrics", dependencies=[Depends(auth)], response_class=PlainTextResponse)
    def prometheus_metrics():
        from . import llm_gateway
        return PlainTextResponse(metrics_mod.render(http_metrics, ctx.store, ctx.repo.slug, llm_gateway.enabled()),
                                 media_type="text/plain; version=0.0.4")

    @app.get("/reporting/runs", dependencies=[Depends(auth)])
    def reporting_runs(implemented: bool | None = None):
        rows = reporting.run_rows(ctx.store)
        return rows if implemented is None else [r for r in rows if bool(r.get("implemented")) == implemented]

    @app.get("/reporting/summary", dependencies=[Depends(auth)])
    def reporting_summary():
        return reporting.summary(ctx.store)

    @app.get("/reporting/stages", dependencies=[Depends(auth)])
    def reporting_stages():
        return reporting.stage_rows(ctx.store)

    @app.get("/reporting/stage-summary", dependencies=[Depends(auth)])
    def reporting_stage_summary():
        return reporting.stage_summary(ctx.store)

    @app.get("/reporting/approvals", dependencies=[Depends(auth)])
    def reporting_approvals():
        return reporting.approval_rows(ctx.store)

    @app.get("/dashboards", dependencies=[Depends(auth)])
    def dashboards():
        """Where the Grafana dashboards are (Backstage links to them)."""
        return reporting.dashboard_links()

    def node_or_404(nid: str):
        g = ctx.store.load_graph()
        if nid not in g.nodes:
            raise HTTPException(404, f"node {nid} not found")
        return g, g.nodes[nid]

    @app.get("/health")
    def health():
        snap = ctx.store.latest_snapshot(ctx.repo.slug)
        return {"ok": True, "indexed": snap is not None, "commit": snap and snap["commit_sha"],
                "boards": type(ctx.boards).__name__}

    # ── repository ─────────────────────────────────────────────
    @app.post("/index", dependencies=[Depends(auth)])
    def index(body: IndexIn):
        with ctx._index_lock:
            if body.sync:
                ctx.repo.sync()
            out = ctx.indexer.index(force_full=body.force_full)
        if getattr(ctx.semantic, "auto", False):           # the code changed: re-embed what changed
            threading.Thread(target=ctx.semantic.refresh, name="semantic-after-index", daemon=True).start()
        return out

    # ── semantic search and the AI Assistant ────────────────────
    @app.get("/semantic/search", dependencies=[Depends(auth)])
    def semantic_search(q: str, k: int = 8, sources: str | None = None, kinds: str | None = None,
                        min_score: float = 0.0):
        if not ctx.semantic.index.docs:
            raise HTTPException(503, "the semantic index is still being built; try again in a minute")
        split = lambda v: [x.strip() for x in v.split(",") if x.strip()] if v else None
        return ctx.semantic.index.search(q, k=max(1, min(k, 50)), sources=split(sources), kinds=split(kinds),
                                         min_score=min_score)

    @app.get("/semantic/status", dependencies=[Depends(auth)])
    def semantic_status():
        return ctx.semantic.status()

    @app.post("/semantic/refresh", dependencies=[Depends(auth)])
    def semantic_refresh():
        return ctx.semantic.refresh()

    @app.get("/catalog/entity", dependencies=[Depends(auth)])
    def catalog_entity(ref: str):
        """One Backstage catalog entity, read with the engine's read-only token."""
        from .semantic import entity_summary, parse_entity_ref
        import httpx
        parsed = parse_entity_ref(ref)
        if parsed is None:
            raise HTTPException(400, "ref must look like component:default/name")
        bs = ctx.semantic.backstage
        if not bs.enabled:
            raise HTTPException(503, "no Backstage token (CI_BACKSTAGE_TOKEN); start Backstage with scripts/start-backstage.sh")
        try:
            e = bs.entity(*parsed)
        except httpx.HTTPError as err:
            raise HTTPException(503, f"Backstage is not reachable: {err}") from err
        if e is None:
            raise HTTPException(404, f"no catalog entity {parsed[0]}:{parsed[1]}/{parsed[2]}")
        return entity_summary(e)

    @app.post("/assistant/ask", dependencies=[Depends(auth)])
    def assistant_ask(body: AskIn):
        from .assistant import AssistantError, ask
        if not body.question.strip():
            raise HTTPException(400, "empty question")
        question, conv = body.question.strip()[:2000], (body.conversation or "")[:40] or None
        try:
            out = ask(ctx, question, body.history[-10:], body.user[:100], conv)
        except AssistantError as e:
            raise HTTPException(e.status, str(e)) from e
        if conv:
            history().add(body.user[:100], conv, question, out)
        return out

    # each person's own conversations (the Backstage backend passes the signed-in user; it never lets one name another)
    def history():
        if getattr(ctx, "assistant_history", None) is None:
            from .assistant_history import History
            ctx.assistant_history = History(ctx.store)
        return ctx.assistant_history

    @app.get("/assistant/conversations", dependencies=[Depends(auth)])
    def conversations(user: str):
        return history().list(user[:100])

    @app.get("/assistant/conversations/{cid}", dependencies=[Depends(auth)])
    def conversation(cid: str, user: str):
        c = history().get(user[:100], cid)
        if c is None:
            raise HTTPException(404, "no such conversation (or it is older than the history keeps)")
        return c

    @app.delete("/assistant/conversations/{cid}", dependencies=[Depends(auth)])
    def delete_conversation(cid: str, user: str):
        if not history().delete(user[:100], cid):
            raise HTTPException(404, "no such conversation")
        return {"deleted": cid}

    @app.get("/repo", dependencies=[Depends(auth)])
    def repo():
        g = ctx.store.load_graph()
        snap = ctx.store.latest_snapshot(ctx.repo.slug)
        if not snap:
            raise HTTPException(409, "repository not indexed yet; POST /index")
        rnode = next(n for n in g.nodes.values() if n.kind == "repository")
        modules = []
        cov = defaultdict(Counter)
        for nid, n in g.nodes.items():
            if n.kind == "method" and _testable(g, nid) and n.attrs.get("visibility") in ("public", "package"):
                cov[n.module][coverage(g, nid)["status"]] += 1
        base = {b["module"]: b for b in ctx.store.baselines()}
        for n in sorted((n for n in g.nodes.values() if n.kind == "module"), key=lambda n: n.name):
            modules.append({**n.to_dict(), "coverage": dict(cov.get(n.name, {})),
                            "baseline": base.get(n.name, {}).get("summary"),
                            "url": f"{ctx.repo.url}/tree/{ctx.repo.branch}/{n.name}"})
        mod_edges = [e.to_dict() for e in g.edges.values() if e.kind in ("DEPENDS_ON", "CALLS_SERVICE")
                     and e.src.startswith("module:") and e.dst.startswith("module:")]
        commits = sorted((n for n in g.nodes.values() if n.kind == "commit"), key=lambda n: n.attrs["date"], reverse=True)[:20]
        contract = [{"src": e.src, "src_name": g.nodes[e.src].name, "dst": e.dst, "dst_name": g.nodes[e.dst].name,
                     "path": e.attrs.get("path"), "config_key": e.attrs.get("config_key"),
                     "url": ctx.blob(g.nodes[e.src].file, g.nodes[e.src].line_start)}
                    for e in g.edges.values() if e.kind == "HTTP_CALLS" and e.attrs.get("unmatched")]
        ci = [n.to_dict() for n in g.nodes.values() if n.kind == "ci"]
        externals = [n.to_dict() for n in g.nodes.values() if n.kind == "external"]
        return {"repository": rnode.to_dict(), "slug": ctx.repo.slug, "url": ctx.repo.url, "snapshot": snap,
                "modules": modules, "module_edges": mod_edges, "ci": ci, "externals": externals,
                "recent_commits": [c.to_dict() for c in commits], "contract_warnings": contract,
                "stats": g.stats(), "snapshots": ctx.store.snapshots(ctx.repo.slug, 10)}

    @app.get("/snapshots/{sid}/changes", dependencies=[Depends(auth)])
    def snapshot_changes(sid: int):
        return ctx.store.snapshot_changes(sid)

    # ── graph queries ──────────────────────────────────────────
    @app.get("/graph/search", dependencies=[Depends(auth)])
    def search(q: str, kinds: str | None = None, limit: int = 25):
        g = ctx.store.load_graph()
        ks = set(kinds.split(",")) if kinds else None
        res = ctx.search_index().search([q], limit=limit, kinds=ks)
        ql = q.lower()  # exact substring hits first (typing a class name should find it)
        sub = [{"id": nid, "kind": n.kind, "name": n.name, "module": n.module, "score": 99}
               for nid, n in g.nodes.items() if ql in n.name.lower() and (not ks or n.kind in ks)
               and n.kind not in ("commit", "file", "package")][:limit]
        seen, out = set(), []
        for r in sub + res:
            if r["id"] not in seen:
                seen.add(r["id"])
                out.append(r)
        return out[:limit]

    @app.get("/graph/node", dependencies=[Depends(auth)])
    def node(id: str = Query(...)):
        g, n = node_or_404(id)
        group = lambda es, attr: {k: sorted([{"id": getattr(e, attr), "name": g.nodes[getattr(e, attr)].name,
                                              "kind": g.nodes[getattr(e, attr)].kind, "derivation": e.derivation,
                                              "confidence": e.confidence} for e in v], key=lambda x: x["name"])[:50]
                                  for k, v in _by_kind(es).items()}
        out_e = [e for e in g.out.get(id, []) if e.kind != "CONTAINS"]
        in_e = [e for e in g.inc.get(id, []) if e.kind not in ("CONTAINS", "MODIFIES")]
        children = [{"id": c, "name": g.nodes[c].name, "kind": g.nodes[c].kind, "line": g.nodes[c].line_start,
                     "coverage": coverage(g, c)["status"] if g.nodes[c].kind == "method" else None}
                    for c in g.children(id)]
        commits = [{"id": e.src, "name": g.nodes[e.src].name, "date": g.nodes[e.src].attrs.get("date"),
                    "url": g.nodes[e.src].attrs.get("url")} for e in g.inc.get(f"file:{n.file}", []) if e.kind == "MODIFIES"] if n.file else []
        return {"node": n.to_dict(), "url": ctx.blob(n.file, n.line_start) if n.file else None,
                "outgoing": group(out_e, "dst"), "incoming": group(in_e, "src"), "children": children[:200],
                "ancestors": [{"id": a, "name": g.nodes[a].name, "kind": g.nodes[a].kind} for a in g.ancestors(id)],
                "coverage": coverage(g, id) if n.kind in ("method", "class", "endpoint") else None,
                "commits": sorted(commits, key=lambda c: c["date"] or "", reverse=True)[:8]}

    @app.get("/graph/neighborhood", dependencies=[Depends(auth)])
    def neighborhood(id: str = Query(...), include_contains: bool = True):
        g, n = node_or_404(id)
        ids = {id}
        es = []
        for e in g.out.get(id, []) + g.inc.get(id, []):
            if e.kind in ("MODIFIES",) or (e.kind == "CONTAINS" and not include_contains):
                continue
            ids.update((e.src, e.dst))
            es.append(e)
        nodes = [{**g.nodes[i].to_dict(), "url": ctx.blob(g.nodes[i].file, g.nodes[i].line_start) if g.nodes[i].file else None}
                 for i in ids]
        return {"nodes": nodes[:300], "edges": [e.to_dict() for e in es][:600]}

    @app.post("/impact", dependencies=[Depends(auth)])
    def impact(body: ImpactIn):
        g = ctx.store.load_graph()
        missing = [s.node_id for s in body.seeds if s.node_id not in g.nodes]
        if missing:
            raise HTTPException(404, f"unknown nodes: {missing}")
        res = analyze(g, [Seed(s.node_id, s.change) for s in body.seeds])
        pseudo = {"ticket_id": "query", "impact": res, "scope": {"seeds": [s.model_dump() | {"reason": "query"} for s in body.seeds],
                                                                  "additions": []}}
        return {"impact": res, "graph": run_graph(g, pseudo, ctx.blob)}

    # ── tickets & runs ─────────────────────────────────────────
    @app.get("/tickets", dependencies=[Depends(auth)])
    def tickets(top: int = 30):
        try:
            items = ctx.boards.list_items(top=top)
        except AzureAuthError as e:
            raise HTTPException(503, str(e))
        runs = defaultdict(list)
        for r in sorted(ctx.store.list_runs(1000), key=lambda r: r["created_at"]):
            runs[r["ticket_id"]].append({**r, "run_no": len(runs[r["ticket_id"]]) + 1})
        return [{**i, "runs": runs.get(str(i["id"]), [])[::-1][:3]} for i in items]

    @app.get("/tickets/{tid}", dependencies=[Depends(auth)])
    def ticket(tid: int):
        try:
            return ctx.boards.get(tid)
        except AzureAuthError as e:
            raise HTTPException(503, str(e))
        except KeyError:
            raise HTTPException(404, f"work item {tid} not found")

    @app.post("/tickets/{tid}/runs", dependencies=[Depends(auth)])
    def start_run(tid: int, fresh: bool = False, budget_usd: float | None = None):
        """Start an analysis. budget_usd: what this run may spend in LiteLLM (default: the ci-ticket-run budget)."""
        from . import llm_gateway
        if not ctx.store.latest_snapshot(ctx.repo.slug):
            raise HTTPException(409, "repository not indexed yet")
        if budget_usd is not None:
            if not llm_gateway.enabled() or ctx.gateway is None:
                raise HTTPException(409, "a per-run budget needs the LiteLLM gateway (CI_LLM_GATEWAY)")
            if not 0 < budget_usd <= llm_gateway.MAX_RUN_BUDGET_USD:
                raise HTTPException(400, f"budget_usd must be more than 0 and at most "
                                         f"{llm_gateway.MAX_RUN_BUDGET_USD:g} (CI_MAX_RUN_BUDGET_USD)")
        return ctx.pipeline.start(tid, fresh=fresh, budget_usd=budget_usd)

    @app.get("/runs", dependencies=[Depends(auth)])
    def runs(limit: int = 50):
        return ctx.store.list_runs(limit)

    @app.get("/runs/{rid}", dependencies=[Depends(auth)])
    def run(rid: str):
        r = ctx.store.get_run(rid)
        if not r:
            raise HTTPException(404, "run not found")
        r["approvals"] = ctx.store.approvals(rid)
        r["run_no"] = ctx.store.run_number(rid)
        return r

    @app.get("/runs/{rid}/graph", dependencies=[Depends(auth)])
    def run_graph_ep(rid: str):
        r = ctx.store.get_run(rid)
        if not r:
            raise HTTPException(404, "run not found")
        return run_graph(ctx.store.load_graph(), r, ctx.blob)

    # ── cost and Langfuse traces ───────────────────────────────
    @app.get("/costs", dependencies=[Depends(auth)])
    def costs():
        """Spending across all runs and per ticket (API-equivalent; runs use the Claude subscription)."""
        return tracing.cost_overview(ctx.store)

    @app.get("/runs/{rid}/costs", dependencies=[Depends(auth)])
    def run_costs(rid: str):
        """Per-agent cost, tokens and the ordered steps of one run, with links to its Langfuse traces."""
        if not ctx.store.get_run(rid):
            raise HTTPException(404, "run not found")
        return tracing.public_summary(tracing.build_run(ctx.store, rid, tracing.load_runs(ctx.store)))

    # numbers straight from Langfuse (it does the adding up); 503 when Langfuse is off or unreachable
    from . import langfuse_read

    def from_langfuse(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except langfuse_read.LangfuseUnavailable as e:
            raise HTTPException(503, str(e))

    @app.get("/mcp", dependencies=[Depends(auth)])
    async def mcp_info():
        """The read-only MCP server for developers' Claude Code: its tools, how to connect, and (from Langfuse) how
        it is used. Usage is null when Langfuse is off or unreachable; the rest still answers."""
        from . import mcp_server
        info = await mcp_server.describe()
        try:
            info["usage"], info["usage_error"] = await asyncio.to_thread(langfuse_read.mcp_usage), None
        except Exception as e:                      # Langfuse off or down: show the tools anyway
            info["usage"], info["usage_error"] = None, str(e)[:200]
        return info

    @app.get("/langfuse/overview", dependencies=[Depends(auth)])
    def lf_overview():
        """Spending per ticket (Langfuse session) and per model, as Langfuse totals them."""
        return from_langfuse(langfuse_read.overview)

    @app.get("/langfuse/sessions/{ticket}", dependencies=[Depends(auth)])
    def lf_session(ticket: str, run_id: str | None = None):
        """One ticket's session: its total and every trace (agent session) with cost and status."""
        if not ticket.isdigit():
            raise HTTPException(400, "ticket must be a number")
        return from_langfuse(langfuse_read.session, ticket, run_id)

    @app.get("/langfuse/traces/{trace_id}", dependencies=[Depends(auth)])
    def lf_trace(trace_id: str):
        """Inside one trace: cost per agent, per agent run, and the steps in order."""
        if not (len(trace_id) == 32 and all(c in "0123456789abcdef" for c in trace_id)):
            raise HTTPException(400, "bad trace id")
        return from_langfuse(langfuse_read.trace, trace_id)

    # LiteLLM gateway: where models and per-run budgets are set (read-only here; changes are made in its UI)
    @app.get("/llm-gateway", dependencies=[Depends(auth)])
    def gateway_status():
        """Is the gateway on, where is its UI, and which real model is behind each agent's LiteLLM model."""
        from . import llm_gateway
        from .agentic.agents import agent_config
        out = {"enabled": llm_gateway.enabled(), "url": llm_gateway.URL, "ui": llm_gateway.URL + "/ui",
               "team": llm_gateway.TEAM, "budget_id": llm_gateway.BUDGET_ID}
        if not out["enabled"]:
            return out
        if ctx.gateway is None:
            return {**out, "error": getattr(ctx, "gateway_error", "not configured")}
        try:
            cfg = agent_config()
            budgets = {b["budget_id"]: b.get("max_budget") for b in (ctx.gateway._req("GET", "/budget/list") or [])}
            default = budgets.get(llm_gateway.BUDGET_ID)
            return {**out, "agents": cfg["models"], "models": cfg.get("resolved", {}),
                    "per_run_budget_usd": default, "budget_choices": llm_gateway.budget_choices(default),
                    "max_run_budget_usd": llm_gateway.MAX_RUN_BUDGET_USD}
        except llm_gateway.GatewayError as e:
            return {**out, "error": str(e)}

    @app.get("/runs/{rid}/budget", dependencies=[Depends(auth)])
    def run_budget(rid: str):
        """The run's LiteLLM key: spent, limit, remaining (null when the run has no key)."""
        from . import llm_gateway
        run = ctx.store.get_run(rid)
        if run is None:
            raise HTTPException(404, "run not found")
        if ctx.gateway is None or not run.get("llm_gateway"):
            return {"run_id": rid, "budget": None}
        try:
            return {"run_id": rid, "budget": ctx.gateway.budget(run), "ui": llm_gateway.URL + "/ui"}
        except llm_gateway.GatewayError as e:
            raise HTTPException(503, str(e))

    @app.get("/insights", dependencies=[Depends(auth)])
    def get_insights(tickets: str = "14,15"):
        """Compare tickets agent by agent (Langfuse numbers), flag what is consistently expensive, suggest fixes."""
        from . import insights as I
        ids = [t.strip() for t in tickets.split(",") if t.strip()]
        if not ids or not all(t.isdigit() for t in ids) or len(ids) > 10:
            raise HTTPException(400, "tickets must be a comma list of up to 10 work item numbers")
        return from_langfuse(I.insights, ctx.store, ctx.s.data, ids)

    class Decision(BaseModel):
        decision: str
        actor: str
        note: str | None = None

    @app.post("/insights/suggestions/{sid}", dependencies=[Depends(auth)])
    def decide_suggestion(sid: str, body: Decision):
        """Record a human's yes / no on a suggestion; nothing changes in the code until it is applied and re-run."""
        from . import insights as I
        if len(sid) > 80 or not all(c.isalnum() or c in ":-_" for c in sid):
            raise HTTPException(400, "bad suggestion id")
        try:
            return I.decide(ctx.s.data, sid, body.decision, body.actor, body.note)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.post("/observability/export", dependencies=[Depends(auth)])
    def export_traces(run_id: str | None = None, force: bool = False):
        """(Re)send one run, or every run, to Langfuse. Safe to repeat: ids are stable, so traces are updated."""
        if tracing.settings() is None:
            raise HTTPException(409, "Langfuse is not configured")
        if run_id:
            if not ctx.store.get_run(run_id):
                raise HTTPException(404, "run not found")
            return [tracing.export_run(ctx.store, run_id, force=force)]
        return tracing.export_all(ctx.store, force=force)

    @app.get("/runs/{rid}/events", dependencies=[Depends(auth)])
    def events(rid: str, after: int = 0):
        return ctx.store.events(rid, after)

    @app.get("/runs/{rid}/stream", dependencies=[Depends(auth)])
    async def stream(rid: str, after: int = 0):
        async def gen():
            last, idle = after, 0
            while idle < 600:
                evs = ctx.store.events(rid, last)
                for e in evs:
                    last = e["id"]
                    yield f"id: {e['id']}\nevent: run-event\ndata: {json.dumps(e, default=str)}\n\n"
                r = ctx.store.get_run(rid)
                if r and r["state"] != "running" and not evs:
                    yield f"event: run-state\ndata: {json.dumps({'state': r['state']})}\n\n"
                    return
                idle = 0 if evs else idle + 1
                await asyncio.sleep(0.5)
        return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    @app.post("/runs/{rid}/decision", dependencies=[Depends(auth)])
    def decision(rid: str, body: DecisionIn):
        if body.decision not in ("approved", "rejected"):
            raise HTTPException(400, "decision must be approved or rejected")
        try:
            return ctx.pipeline.decide(rid, body.gate, body.decision, body.actor, body.comment, body.post_to_ticket)
        except KeyError:
            raise HTTPException(404, "run not found")
        except ValueError as e:
            raise HTTPException(409, str(e))

    @app.post("/runs/{rid}/resume", dependencies=[Depends(auth)])
    def resume(rid: str, body: ImplementIn):
        try:
            return ctx.pipeline.resume(rid, body.actor)
        except KeyError:
            raise HTTPException(404, "run not found")
        except ValueError as e:
            raise HTTPException(409, str(e))

    @app.post("/runs/{rid}/answers", dependencies=[Depends(auth)])
    def answers(rid: str, body: AnswersIn):
        try:
            return ctx.pipeline.answer(rid, body.answers, body.actor)
        except KeyError:
            raise HTTPException(404, "run not found")
        except ValueError as e:
            raise HTTPException(409, str(e))

    @app.post("/runs/{rid}/implement", dependencies=[Depends(auth)])
    def implement(rid: str, body: ImplementIn):
        from .workspace import NotApproved
        try:
            return ctx.implementation.start(rid, body.actor)
        except KeyError:
            raise HTTPException(404, "run not found")
        except NotApproved as e:
            raise HTTPException(409, str(e))
        except ValueError as e:
            raise HTTPException(409, str(e))

    @app.post("/runs/{rid}/continue", dependencies=[Depends(auth)])
    def continue_work(rid: str, body: ContinueIn):
        from .workspace import NotApproved
        try:
            return ctx.implementation.continue_work(rid, body.actor, body.instructions)
        except KeyError:
            raise HTTPException(404, "run not found")
        except (NotApproved, ValueError) as e:
            raise HTTPException(409, str(e))

    @app.post("/runs/{rid}/recheck", dependencies=[Depends(auth)])
    def recheck(rid: str, body: ImplementIn):
        from .workspace import NotApproved
        try:
            return ctx.implementation.recheck(rid, body.actor)
        except KeyError:
            raise HTTPException(404, "run not found")
        except (NotApproved, ValueError) as e:
            raise HTTPException(409, str(e))

    @app.post("/runs/{rid}/pull-request", dependencies=[Depends(auth)])
    def pull_request(rid: str, body: ImplementIn):
        from .workspace import NotApproved
        try:
            return ctx.implementation.create_pr(rid, body.actor)
        except KeyError:
            raise HTTPException(404, "run not found")
        except (NotApproved, ValueError) as e:
            raise HTTPException(409, str(e))
        except RuntimeError as e:
            raise HTTPException(502, str(e))

    # ── tests ──────────────────────────────────────────────────
    @app.get("/tests/baselines", dependencies=[Depends(auth)])
    def baselines():
        return {"baselines": ctx.store.baselines(), "jobs": ctx.baseline_jobs}

    @app.post("/tests/baselines", dependencies=[Depends(auth)])
    def run_baselines(body: BaselineIn):
        g = ctx.store.load_graph()
        bad = [m for m in body.modules if f"module:{m}" not in g.nodes]
        if bad:
            raise HTTPException(404, f"unknown modules {bad}")
        sha = ctx.repo.head()

        def job():
            for m in body.modules:
                ctx.baseline_jobs[m] = "running"
                res = run_module_tests(ctx.repo.path, m)
                ctx.store.save_baseline(sha, m, res["summary"], res["results"])
                ctx.baseline_jobs[m] = "done"
        threading.Thread(target=job, daemon=True).start()
        return {"started": body.modules, "commit": sha}

    return app


def _by_kind(edges):
    out = defaultdict(list)
    for e in edges:
        out[e.kind].append(e)
    return out
