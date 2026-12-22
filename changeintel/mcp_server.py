"""Read-only MCP server: what Change Intelligence knows about the code, for any MCP client (Claude Code, an IDE).

  claude mcp add --scope user change-intel \\
    --env PYTHONPATH=<this repo> -- <this repo>/.venv/bin/python -m changeintel mcp

It asks the running engine (CI_URL, default http://127.0.0.1:8790; CI_SERVICE_TOKEN if the engine uses one) and
never changes anything: no runs started, no approvals, no edits, no model or budget changes. Code can be named the
way a developer would ("ProductService.pauseProduct", "ProductController") instead of graph ids.

Every tool call is traced to Langfuse (same project as the analysis runs, environment "change-intelligence-mcp"):
one trace per call with the arguments, the answer, how long it took and whether it failed, and one child span per
engine request it made. A session groups the calls of one MCP process, i.e. one Claude Code session. Tracing runs
in a background thread, so it never slows down or fails a tool; CI_MCP_TRACE=off turns it off.
"""
from __future__ import annotations

import atexit
import contextvars
import functools
import getpass
import inspect
import os
import queue
import threading
import time
import uuid
from typing import Literal

import logging

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from . import tracing

URL = os.environ.get("CI_URL", "http://127.0.0.1:8790").rstrip("/")
TOKEN = os.environ.get("CI_SERVICE_TOKEN")
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
DOCUMENTS = ("ticket", "validation", "functional-spec", "technical-design", "test-strategy", "code-review", "test-report")
Change = Literal["modify", "behavior", "signature", "remove", "schema", "add"]

mcp = FastMCP(
    "change-intelligence",
    log_level="WARNING",
    instructions=(
        "Change Intelligence knows the subscription-engine code base as a graph (classes, methods, endpoints, tables, "
        "events, tests, service-to-service calls) and the analysis runs done for Azure DevOps tickets. Use what_breaks "
        "before changing code, tests_covering to find the tests to run, and run_summary / run_document to see what "
        "was planned for a ticket. Everything here is read-only."),
)

_transport: httpx.BaseTransport | None = None      # tests install a fake engine here
log = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)   # no per-request log lines on the client's stderr

# What each tool is for, in a question a developer would ask (shown in Backstage).
EXAMPLES = {
    "semantic_search": "How do we stop a customer from pausing too often?",
    "catalog_entity": "Who owns product-inventory-service and what does it depend on?",
    "find_code": "Where is the code that pauses a product?",
    "code_details": "Show me ProductService: what it calls, who calls it, is it tested?",
    "what_breaks": "What breaks if I change the signature of ProductService.pauseProduct?",
    "tests_covering": "Which tests cover ProductController?",
    "repo_overview": "Give me an overview of the subscription-engine services.",
    "list_runs": "Which analysis runs exist for ticket 14?",
    "run_summary": "What was planned for ticket 14?",
    "run_document": "Show me the technical design for the latest run of ticket 14.",
}


class EngineError(RuntimeError):
    pass


# ── tracing (Langfuse) ────────────────────────────────────────────────
# The AI Assistant starts this server per question and sets these, so its tool calls land in the question's session.
TRACE_ENV = os.environ.get("CI_MCP_TRACE_ENV") or "change-intelligence-mcp"
SESSION = os.environ.get("CI_MCP_SESSION") or f"mcp-{time.strftime('%Y%m%d-%H%M')}-{uuid.uuid4().hex[:6]}"   # one MCP process = one Claude Code session
USER = os.environ.get("CI_MCP_USER") or getpass.getuser()
_engine_calls: contextvars.ContextVar[list | None] = contextvars.ContextVar("engine_calls", default=None)
_sink = None            # where finished traces go: a background sender, or a list in the tests


class _Sender:
    """Sends traces to Langfuse from a background thread; drops them (with one warning) if Langfuse is down."""

    def __init__(self, cfg: dict):
        self.cfg, self.q, self.warned = cfg, queue.Queue(maxsize=500), False
        self.thread = threading.Thread(target=self._loop, name="mcp-langfuse", daemon=True)
        self.thread.start()
        atexit.register(self.close)

    def __call__(self, observations: list) -> None:
        try:
            self.q.put_nowait(observations)
        except queue.Full:
            pass

    def _loop(self):
        while (obs := self.q.get()) is not None:
            try:
                tracing.send(obs, self.cfg)
            except Exception as e:                      # never the tool's problem
                if not self.warned:
                    log.warning("Langfuse tracing failed (%s); tool calls are not traced until it is back", e)
                    self.warned = True
            else:
                self.warned = False

    def close(self):
        self.q.put(None)
        self.thread.join(timeout=5)


def _get_sink():
    global _sink
    if _sink is None:
        cfg = None if os.environ.get("CI_MCP_TRACE", "").lower() in ("off", "0", "false") else tracing.settings()
        _sink = _Sender(cfg) if cfg else (lambda observations: None)
    return _sink


def traced(fn):
    """Trace one tool call: arguments, answer, time taken, error, and the engine requests it made."""
    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        calls: list[dict] = []
        token = _engine_calls.set(calls)
        start, out, err = time.time(), None, None
        try:
            out = fn(*args, **kwargs)
            return out
        except Exception as e:
            err = e
            raise
        finally:
            _engine_calls.reset(token)
            try:
                bound = sig.bind(*args, **kwargs)
                bound.apply_defaults()
                _get_sink()(_observations(fn.__name__, dict(bound.arguments), out, err, start, time.time(), calls))
            except Exception:
                log.debug("could not trace %s", fn.__name__, exc_info=True)
    return wrapper


def _size(out) -> int:
    if out is None:
        return 0
    return len(out) if isinstance(out, (list, str)) else len(out.get("impacted") or out.get("plan") or out)


def _observations(tool: str, args: dict, out, err, start: float, end: float, calls: list[dict]) -> list:
    trace_id, root = uuid.uuid4().hex, uuid.uuid4().hex[:16]
    common = {"session": SESSION, "user": USER, "environment": TRACE_ENV}
    meta = {"source": "mcp", "tool": tool, "duration_ms": round((end - start) * 1000), "engine_requests": len(calls),
            "result_items": _size(out), "engine": URL}
    obs = [tracing.Obs(id=root, trace_id=trace_id, parent=None, name=tool, type="tool", start=start, end=end,
                       input=args, output=out if err is None else None, metadata=meta,
                       level="ERROR" if err else None, status=str(err)[:300] if err else None,
                       trace={"name": f"mcp · {tool}", "tags": ["mcp", tool], "input": args,
                              "output": out if err is None else {"error": str(err)[:400]}, "metadata": meta},
                       **common)]
    for i, c in enumerate(calls):
        obs.append(tracing.Obs(id=uuid.uuid4().hex[:16], trace_id=trace_id, parent=root, name=f"{c['method']} {c['path']}",
                               type="span", start=c["start"], end=c["end"], input=c.get("input"),
                               metadata={"status": c["status"], "order": i + 1},
                               level="ERROR" if c["status"] == "unreachable" or (isinstance(c["status"], int) and c["status"] >= 400) else None,
                               **common))
    return obs


# ── talking to the engine ─────────────────────────────────────────────
def _get(path: str, **params):
    return _call("GET", path, params=params)


def _call(method: str, path: str, **kw):
    headers = {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}
    calls, start = _engine_calls.get(), time.time()
    record = lambda status: calls is not None and calls.append(
        {"method": method, "path": path, "status": status, "start": start, "end": time.time(),
         "input": {k: v for k, v in (kw.get("params") or kw.get("json") or {}).items() if v is not None} or None})
    try:
        with httpx.Client(base_url=URL, timeout=60, headers=headers, transport=_transport) as c:
            r = c.request(method, path, **kw)
    except httpx.HTTPError as e:
        record("unreachable")
        raise EngineError(f"the Change Intelligence engine at {URL} is not reachable ({e.__class__.__name__}); "
                          "start it with: python -m changeintel serve") from e
    record(r.status_code)
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        raise EngineError(f"{detail}"[:400])
    return r.json()


ID_PREFIXES = ("method", "class", "endpoint", "table", "event", "config", "external", "module", "package", "file")


def _id_candidates(name: str) -> list[str]:
    """Graph ids `name` may stand for. Agents pass ids as they read them, sometimes without the kind in front
    ("module/pkg.Class#m(...)", "module:table") or with semantic_search's "code:" in front."""
    if name.startswith("code:"):
        name = name[5:]
    head = name.split(":", 1)[0]
    if ":" in name and head in ID_PREFIXES:                # a whole id (method:module/pkg.Class#m(...))
        return [name]
    if "#" in name and "/" in name:
        return [f"method:{name}"]
    if "/" in name and " " not in name:
        return [f"class:{name}", f"package:{name}"]
    if ":" in name and " " in name.split(":", 1)[1]:       # module:GET /path
        return [f"endpoint:{name}"]
    if ":" in name:                                        # module:table_name, module:config.key
        return [f"table:{name}", f"config:{name}"]
    return []


def _resolve(name: str) -> str:
    """A graph id, or the node a developer means by a name: "ProductService" (the class), "ProductService.pauseProduct"
    (that method), "pauseProduct" (the method, if only one class has it; otherwise the choices are listed)."""
    name = name.strip()
    if name.startswith("code:"):                           # a semantic_search ref
        name = name[5:]
    candidates = _id_candidates(name)
    if len(candidates) == 1 and name.split(":", 1)[0] in ID_PREFIXES:
        return candidates[0]                               # a whole id: no lookup needed
    for c in candidates:
        try:
            _get("/graph/node", id=c)
            return c
        except EngineError:
            continue
    if candidates:
        name = name.split("#")[-1] if "#" in name else name.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    want = name.split("(")[0].strip().lower()
    hits = _get("/graph/search", q=want.split(".")[-1], limit=300)
    if not hits:
        raise EngineError(f"nothing in the code graph matches '{name}'; try find_code first")
    simple = lambda h: h["name"].split("(")[0].lower()
    exact = [h for h in hits if simple(h) == want]
    if not exact and "." not in want:                     # a bare method name: Class.method
        exact = [h for h in hits if simple(h).split(".")[-1] == want and h["kind"] in ("method", "test_method")]
    if len(exact) > 1:
        raise EngineError(f"'{name}' matches {len(exact)} nodes; name one of them (or pass its id): "
                          + "; ".join(f"{h['name']} [{h['kind']}, {h.get('module')}] id={h['id']}" for h in exact[:8]))
    if not exact:
        raise EngineError(f"no exact match for '{name}'. Closest: " + "; ".join(f"{h['name']} [{h['kind']}]" for h in hits[:6])
                          + ". Use one of these names or find_code.")
    return exact[0]["id"]


def _short(n: dict, *extra: str) -> dict:
    keep = ("id", "kind", "name", "module", "file", "line", "level", "score", *extra)
    return {k: n[k] for k in keep if n.get(k) not in (None, "", [])}


# ── search by meaning ─────────────────────────────────────────────────
Source = Literal["code", "run", "catalog", "doc"]


@mcp.tool(annotations=READ_ONLY)
@traced
def semantic_search(query: str, sources: list[Source] | None = None, limit: int = 8) -> list[dict]:
    """Search by meaning, not exact words, across the subscription-engine code (classes, methods, endpoints, tables,
    events, tests), ticket analysis runs, the Backstage catalog (services, APIs, systems, teams, repositories) and
    TechDocs pages. Each hit has a `ref` (cite it as [[ref]]), a title, a link, a score (0-1) and a snippet.
    Start here when the question is in plain words; then use code_details / what_breaks / run_summary for detail."""
    hits = _get("/semantic/search", q=query, k=max(1, min(limit, 20)),
                sources=",".join(sources) if sources else None)
    return [{k: h[k] for k in ("ref", "source", "kind", "title", "url", "score", "snippet", "module", "file", "ticket")
             if h.get(k) not in (None, "")} for h in hits]


@mcp.tool(annotations=READ_ONLY)
@traced
def catalog_entity(ref: str) -> dict:
    """One Backstage catalog entity: description, owner, system, lifecycle, links, where its code and docs are, and
    its relations (dependsOn, providesApi, ownedBy, ...). `ref` is kind:namespace/name, e.g.
    component:default/product-inventory-service, or a `catalog:` ref from semantic_search."""
    return _get("/catalog/entity", ref=ref)


# ── the code ──────────────────────────────────────────────────────────
@mcp.tool(annotations=READ_ONLY)
@traced
def find_code(query: str, kind: str | None = None, limit: int = 15) -> list[dict]:
    """Search the code graph by name or words. kind narrows it: class, method, endpoint, table, event, test,
    test_method, config, module, external. Returns ids to pass to the other tools (names work too)."""
    return _get("/graph/search", q=query, kinds=kind, limit=max(1, min(limit, 50)))


@mcp.tool(annotations=READ_ONLY)
@traced
def code_details(node: str) -> dict:
    """One class, method, endpoint, table...: where it is (with a GitHub link), what it calls and uses, what calls
    and uses it, whether tests cover it, and the latest commits touching its file."""
    d = _get("/graph/node", id=_resolve(node))
    trim = lambda groups: {k: [x["name"] for x in v[:10]] + ([f"... {len(v) - 10} more"] if len(v) > 10 else [])
                           for k, v in groups.items()}
    return {"node": _short({**d["node"], "line": d["node"].get("line_start")}, "attrs"), "url": d.get("url"),
            "uses": trim(d["outgoing"]), "used_by": trim(d["incoming"]),
            "members": [f"{c['name']}" + (f" [tests: {c['coverage']}]" if c.get("coverage") else "")
                        for c in d["children"][:40]],
            "coverage": d.get("coverage"),
            "recent_commits": [f"{c.get('date', '')[:10]} {c['name']}" for c in d.get("commits", [])[:5]]}


@mcp.tool(annotations=READ_ONLY)
@traced
def what_breaks(nodes: list[str], change: Change = "modify") -> dict:
    """What a change to these classes/methods/endpoints/tables affects: other components ranked HIGH/MEDIUM/LOW
    (each with the path that links it), services and cross-service calls, endpoints, tables, events, files, and
    which tests to update, re-run or are missing. change: modify | behavior | signature | remove | schema | add."""
    seeds = [{"node_id": _resolve(n), "change": change} for n in nodes[:10]]
    imp = _call("POST", "/impact", json={"seeds": seeds})["impact"]
    t = imp["tests"]
    return {
        "changed": [s["node_id"] for s in seeds], "counts": imp["counts"],
        "services": imp["services"],
        "components": [_short(c, "stereotype") for c in imp["components"][:25]],
        "impacted": [_short(i, "depth", "path") for i in imp["impacted"][:40]],
        "endpoints": [i["name"] for i in imp["endpoints"]], "tables": [i["name"] for i in imp["tables"]],
        "events": [i["name"] for i in imp["events"]], "externals": [i["name"] for i in imp["externals"]],
        "files": imp["files"][:40],
        "tests": {"update": [x["name"] for x in t["update"]][:25], "rerun": [x["name"] for x in t["rerun"]][:25],
                  "missing": [x["name"] for x in t["missing"]][:25]},
        "contract_warnings": imp["contract_warnings"][:10],
    }


@mcp.tool(annotations=READ_ONLY)
@traced
def tests_covering(node: str) -> dict:
    """Which tests cover a method/class/endpoint: direct, via its endpoint, indirect, or only through mocks."""
    nid = _resolve(node)
    d = _get("/graph/node", id=nid)
    return {"node": d["node"]["name"], "id": nid, "coverage": d.get("coverage") or {"status": "n/a", "tests": []}}


@mcp.tool(annotations=READ_ONLY)
@traced
def repo_overview() -> dict:
    """The repository: services (modules) with test coverage and baseline test results, which service calls which,
    unmatched HTTP calls between services, graph size and the indexed commit."""
    r = _get("/repo")
    return {"repository": r["slug"], "url": r["url"], "indexed_commit": r["snapshot"]["commit_sha"],
            "modules": [{"name": m["name"], "coverage": m.get("coverage"), "baseline_tests": m.get("baseline")}
                        for m in r["modules"]],
            "module_dependencies": [f"{e['src'].removeprefix('module:')} -{e['kind']}-> {e['dst'].removeprefix('module:')}"
                                    for e in r["module_edges"]],
            "contract_warnings": [f"{w['src_name']} -> {w['dst_name']} {w.get('path') or ''}" for w in r["contract_warnings"]],
            "graph": {"nodes": r["stats"]["nodes"], "edges": r["stats"]["edges"]}}


# ── tickets and runs ──────────────────────────────────────────────────
@mcp.tool(annotations=READ_ONLY)
@traced
def list_runs(ticket: int | None = None, limit: int = 20) -> list[dict]:
    """Analysis runs, newest first (optionally for one Azure DevOps ticket): id, ticket, title, state, stage."""
    runs = _get("/runs", limit=200)
    if ticket is not None:
        runs = [r for r in runs if str(r["ticket_id"]) == str(ticket)]
    return [{k: r[k] for k in ("id", "ticket_id", "title", "state", "stage")} for r in runs[:max(1, min(limit, 100))]]


@mcp.tool(annotations=READ_ONLY)
@traced
def run_summary(run_id: str) -> dict:
    """What a run decided for its ticket: acceptance contract, scope, ordered plan, test plan, risk, open review
    issues, approvals, and (after implementation) branch, tests and pull request."""
    r = _get(f"/runs/{run_id}")
    req = r.get("requirements") or {}
    plan = r.get("plan") or {}
    tp = r.get("test_plan") or {}
    risk = r.get("risk") or {}
    im = r.get("implementation") or {}
    open_issues = {n: a["reviews"][-1]["issues"] for n, a in (r.get("artifacts") or {}).items()
                   if a.get("reviews") and a["reviews"][-1]["verdict"] != "APPROVED"}
    return {
        "run": {"id": r["id"], "ticket": r["ticket_id"], "title": r.get("title"), "run_no": r.get("run_no"),
                "state": r["state"], "stage": r.get("stage")},
        "acceptance_contract": [f"{x['id']}: {x['text']}" for x in req.get("requirements", [])],
        "scope": {"change": [f"{s['node_id']} ({s.get('change')})" for s in (r.get("scope") or {}).get("seeds", [])][:30],
                  "add": [a.get("name") or a.get("id") for a in (r.get("scope") or {}).get("additions", [])][:30]},
        "plan": [{"n": s["n"], "title": s["title"], "files": s.get("files", []) + s.get("new_files", [])}
                 for s in plan.get("steps", [])],
        "test_plan": [f"{c.get('id')}: {c.get('title')} ({c.get('test_class')})" for c in tp.get("cases", [])][:30],
        "risk": {"score": risk.get("score"), "level": risk.get("level"), "reasons": risk.get("reasons", [])[:8]},
        "open_review_issues": open_issues,
        "approvals": [f"{a.get('gate')}: {a.get('decision')} by {a.get('actor')}" for a in r.get("approvals", [])],
        "implementation": {k: im[k] for k in ("branch", "pr", "verdict") if im.get(k)} or None,
        "documents": sorted((r.get("artifacts") or {}).keys()),
    }


@mcp.tool(annotations=READ_ONLY)
@traced
def run_document(run_id: str, name: Literal[DOCUMENTS]) -> str:  # type: ignore[valid-type]
    """A run's hand-off document in Markdown: ticket, validation, functional-spec, technical-design, test-strategy,
    code-review or test-report (with its review rounds)."""
    r = _get(f"/runs/{run_id}")
    doc = (r.get("artifacts") or {}).get(name)
    if not doc:
        raise EngineError(f"run {run_id} has no {name} yet; it has: {', '.join(sorted(r.get('artifacts') or {})) or 'none'}")
    reviews = "".join(f"\n\n## Review round {v['round']}: {v['verdict']}\n" + "\n".join(f"- {i}" for i in v.get("issues", []))
                      for v in doc.get("reviews", []))
    return f"{doc['content']}{reviews}"


def _param(name: str, p: dict, required: set) -> dict:
    opts = p.get("anyOf") or [p]
    types = [o.get("type") for o in opts if o.get("type") and o.get("type") != "null"]
    kind = types[0] if types else "string"
    if kind == "array":
        kind = f"list of {(opts[0].get('items') or {}).get('type', 'string')}s"
    enum = next((o["enum"] for o in opts if o.get("enum")), None)
    return {"name": name, "type": kind, "required": name in required, "default": p.get("default"), "options": enum}


async def describe() -> dict:
    """The server as Backstage shows it: every tool, what it takes, an example question, and how to connect."""
    from pathlib import Path
    repo = Path(__file__).resolve().parents[1]
    tools = []
    for t in await mcp.list_tools():
        schema = t.inputSchema or {}
        required = set(schema.get("required") or [])
        tools.append({"name": t.name, "description": " ".join((t.description or "").split()),
                      "example": EXAMPLES.get(t.name),
                      "read_only": bool(t.annotations and t.annotations.readOnlyHint),
                      "inputs": [_param(n, p, required) for n, p in (schema.get("properties") or {}).items()]})
    return {"name": "change-intel", "server": mcp.name, "transport": "stdio", "instructions": mcp.instructions,
            "read_only": all(t["read_only"] for t in tools), "engine": URL, "tools": tools,
            "connect": (f"claude mcp add --scope user change-intel --env PYTHONPATH={repo} --env CI_URL={URL} "
                        f"-- {repo}/.venv/bin/python -m changeintel mcp"),
            "check": "claude mcp get change-intel",
            "tracing": {"environment": TRACE_ENV, "off_switch": "CI_MCP_TRACE=off"}}


def main() -> None:
    mcp.run("stdio")
