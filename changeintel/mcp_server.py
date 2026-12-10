"""Read-only MCP server: what Change Intelligence knows about the code, for any MCP client (Claude Code, an IDE).

  claude mcp add --scope user change-intel \\
    --env PYTHONPATH=<this repo> -- <this repo>/.venv/bin/python -m changeintel mcp

It asks the running engine (CI_URL, default http://127.0.0.1:8790; CI_SERVICE_TOKEN if the engine uses one) and
never changes anything: no runs started, no approvals, no edits, no model or budget changes. Code can be named the
way a developer would ("ProductService.pauseProduct", "ProductController") instead of graph ids.
"""
from __future__ import annotations

import os
from typing import Literal

import logging

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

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
logging.getLogger("httpx").setLevel(logging.WARNING)   # no per-request log lines on the client's stderr


class EngineError(RuntimeError):
    pass


def _get(path: str, **params):
    return _call("GET", path, params=params)


def _call(method: str, path: str, **kw):
    headers = {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}
    try:
        with httpx.Client(base_url=URL, timeout=60, headers=headers, transport=_transport) as c:
            r = c.request(method, path, **kw)
    except httpx.HTTPError as e:
        raise EngineError(f"the Change Intelligence engine at {URL} is not reachable ({e.__class__.__name__}); "
                          "start it with: python -m changeintel serve") from e
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        raise EngineError(f"{detail}"[:400])
    return r.json()


def _resolve(name: str) -> str:
    """A graph id, or the node a developer means by a name: "ProductService" (the class), "ProductService.pauseProduct"
    (that method), "pauseProduct" (the method, if only one class has it; otherwise the choices are listed)."""
    name = name.strip()
    if ":" in name and "/" in name:                       # already an id (method:module/pkg.Class#m(...))
        return name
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


# ── the code ──────────────────────────────────────────────────────────
@mcp.tool(annotations=READ_ONLY)
def find_code(query: str, kind: str | None = None, limit: int = 15) -> list[dict]:
    """Search the code graph by name or words. kind narrows it: class, method, endpoint, table, event, test,
    test_method, config, module, external. Returns ids to pass to the other tools (names work too)."""
    return _get("/graph/search", q=query, kinds=kind, limit=max(1, min(limit, 50)))


@mcp.tool(annotations=READ_ONLY)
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
def tests_covering(node: str) -> dict:
    """Which tests cover a method/class/endpoint: direct, via its endpoint, indirect, or only through mocks."""
    nid = _resolve(node)
    d = _get("/graph/node", id=nid)
    return {"node": d["node"]["name"], "id": nid, "coverage": d.get("coverage") or {"status": "n/a", "tests": []}}


@mcp.tool(annotations=READ_ONLY)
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
def list_runs(ticket: int | None = None, limit: int = 20) -> list[dict]:
    """Analysis runs, newest first (optionally for one Azure DevOps ticket): id, ticket, title, state, stage."""
    runs = _get("/runs", limit=200)
    if ticket is not None:
        runs = [r for r in runs if str(r["ticket_id"]) == str(ticket)]
    return [{k: r[k] for k in ("id", "ticket_id", "title", "state", "stage")} for r in runs[:max(1, min(limit, 100))]]


@mcp.tool(annotations=READ_ONLY)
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


def main() -> None:
    mcp.run("stdio")
