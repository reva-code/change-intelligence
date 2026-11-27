"""Tools for the analysis phase (read-only on the code; they record results into the run).

Every tool is a plain async function wrapped with the SDK's @tool. Tests call `tool.handler(args)` directly.
`record_*` tools validate what the agent produces against the code graph (unknown nodes and files are dropped
and reported back to the agent, so it can correct itself) and write it into the run record the UI shows.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

from claude_agent_sdk import create_sdk_mcp_server, tool

from .. import stages
from . import artifacts as A
from ..facts import module_facts
from ..impact import Seed, analyze, component_of
from ..pipeline import add_new_dependencies, classify_outside_file, mentioned_classes, seeds_for_file
from ..retrieval import Index, class_outline, class_source, domain_glossary, endpoint_catalog
from ..risk import score as risk_score
from ..store import Graph, Store


REVIEWED_DOCS = ["functional-spec", "technical-design", "test-strategy"]


def ok(data: Any) -> dict:
    return {"content": [{"type": "text", "text": data if isinstance(data, str) else json.dumps(data, default=str)}]}


def err(msg: str) -> dict:
    return {"content": [{"type": "text", "text": f"ERROR: {msg}"}], "is_error": True}


class AnalysisContext:
    """Everything the analysis tools share for one run."""

    def __init__(self, store: Store, run: dict, repo_root: Path, ci_status_fn: Callable | None = None):
        self.store, self.run, self.repo_root = store, run, repo_root
        self.g: Graph = store.load_graph()
        self.index = Index(self.g)
        self.ci_status_fn = ci_status_fn
        self.seen_candidates: dict[str, dict] = {}
        self.data_dir = Path(store.path).parent

    def artifact(self, name: str, status: str | None = None) -> dict:
        art = A.save(self.run, name, self.data_dir, status)
        self.store.save_run(self.run)
        return art

    def event(self, stage: str, type_: str, message: str, data: dict | None = None) -> None:
        self.run["stage"] = stage
        st = self.run["stages"].setdefault(stage, {})
        if st.get("status") in (None, "pending"):
            st.update({"status": "running", "started": time.time()})
        self.store.add_event(self.run["id"], stage, type_, message, data)
        self.store.save_run(self.run)

    def done(self, stage: str, **meta) -> None:
        self.run["stages"].setdefault(stage, {}).update({"status": "done", "finished": time.time(), **meta})
        self.store.save_run(self.run)


def build_analysis_tools(ctx: AnalysisContext) -> list:
    g = ctx.g

    @tool("get_ticket", "The Azure DevOps work item being analysed (title, description, acceptance criteria, tags, comments).", {})
    async def get_ticket(args):
        t = ctx.run["ticket"]
        return ok({k: t.get(k) for k in ("id", "type", "title", "state", "priority", "tags", "description",
                                          "acceptance_criteria", "related_ids", "comments")})

    @tool("glossary", "Orientation in the code graph: services (TMF API, port, team), JPA entities, and state enums "
          "with their constants. Use it to map business words to code words.", {})
    async def glossary(args):
        return ok(domain_glossary(g))

    @tool("search_graph", "Ranked search over classes, methods, endpoints, tables and events by identifiers, endpoint "
          "paths and enum constants. Pass several terms in one query.",
          {"type": "object", "properties": {"query": {"type": "string"}, "kinds": {"type": "string",
           "description": "optional comma list: class,method,endpoint,table,event"}, "limit": {"type": "integer"}},
           "required": ["query"]})
    async def search_graph(args):
        kinds = set(args["kinds"].split(",")) if args.get("kinds") else None
        res = ctx.index.search([args["query"]], limit=min(int(args.get("limit") or 20), 40), kinds=kinds)
        for r in res:
            ctx.seen_candidates.setdefault(r["id"], r)
        ctx.run["candidates"] = sorted(ctx.seen_candidates.values(), key=lambda r: -r["score"])[:45]
        ctx.event("retrieval", "graph", f"Searched the code graph for “{args['query'][:80]}”: {len(res)} match(es)",
                  {"lit": [r["id"] for r in res[:15]]})
        return ok([{k: r[k] for k in ("id", "kind", "module", "matched")} for r in res])

    @tool("node_details", "Outline of a graph node: for a class its methods (signatures, line, complexity), stereotype "
          "and relations (calls, injects, tests, mocks, persists, exposes).",
          {"type": "object", "properties": {"node_id": {"type": "string"}}, "required": ["node_id"]})
    async def node_details(args):
        nid = args["node_id"]
        if nid not in g.nodes:
            return err(f"unknown node {nid}; use search_graph to find ids")
        cid = component_of(g, nid)
        if g.nodes[cid].kind == "class":
            return ok(class_outline(g, cid, max_methods=25))
        n = g.nodes[nid]
        return ok({"id": nid, "kind": n.kind, "name": n.name, "module": n.module, "file": n.file, "attrs": n.attrs})

    @tool("read_source", "Source code of a class (bounded, with line numbers). Use sparingly: outlines and impact are cheaper.",
          {"type": "object", "properties": {"node_id": {"type": "string"}, "max_lines": {"type": "integer"}},
           "required": ["node_id"]})
    async def read_source(args):
        nid = args["node_id"]
        if nid not in g.nodes:
            return err(f"unknown node {nid}")
        cid = component_of(g, nid)
        return ok(class_source(ctx.repo_root, g, cid, max_lines=min(int(args.get("max_lines") or 160), 220)) or "no source")

    @tool("endpoints", "Every endpoint id per built service (cite these when new code calls another service).", {})
    async def endpoints(args):
        return ok(endpoint_catalog(g))

    @tool("facts", "Verified facts about a module: application class annotations (e.g. scheduling enabled), Flyway "
          "migrations and the next file name, exception handlers, error types, HTTP client beans, URL config keys.",
          {"type": "object", "properties": {"module": {"type": "string"}}, "required": ["module"]})
    async def facts(args):
        if f"module:{args['module']}" not in g.nodes:
            return err(f"unknown module {args['module']}")
        f = module_facts(g, ctx.repo_root, args["module"])
        return ok(f)

    @tool("impact", "Deterministic impact analysis for a set of seeds (node ids with a change kind: modify, behavior, "
          "signature, add, remove, schema). Returns affected components with the reason each is affected, services, "
          "endpoints, tables, tests to update/rerun and missing tests. Does not record anything.",
          {"type": "object", "properties": {"seeds": {"type": "array", "items": {"type": "object", "properties": {
              "node_id": {"type": "string"}, "change": {"type": "string"}}, "required": ["node_id", "change"]}}},
           "required": ["seeds"]})
    async def impact(args):
        seeds = [Seed(s["node_id"], s["change"]) for s in args["seeds"] if s["node_id"] in g.nodes]
        if not seeds:
            return err("none of the seeds exist in the graph")
        r = analyze(g, seeds)
        return ok(_brief(r))

    @tool("record_requirements", "Record the requirements extracted from the work item (ids R1, R2, ...), the "
          "business-term to code-term mapping, search terms, assumptions and open questions.",
          stages.REQUIREMENTS_SCHEMA)
    async def record_requirements(args):
        ctx.run["requirements"] = args
        m = ", ".join(f"{x['ticket_term']}→{x['code_term']}" for x in args.get("domain_mapping", [])[:4])
        ctx.event("requirements", "llm", f"{len(args.get('requirements', []))} requirements extracted; mapped {m}",
                  {"search_terms": args.get("search_terms")})
        ctx.done("requirements")
        ctx.artifact("functional-spec", "draft")
        return ok("recorded functional-spec.md (draft); it now needs a review")

    @tool("record_scope", "Record which existing nodes change (seeds with change kind and reason) and which new "
          "elements are added (each attached to an existing parent node or another addition). Runs the impact "
          "analysis on it and returns the result, including references that were dropped because they do not exist.",
          stages.SCOPE_SCHEMA)
    async def record_scope(args):
        scope, dropped = stages.validate_scope(args, g)
        ctx.run["scope"] = scope
        ctx.event("scope", "llm", f"{len(scope['seeds'])} existing nodes to change, {len(scope['additions'])} additions",
                  {"seeds": [s["node_id"] for s in scope["seeds"]]})
        if dropped:
            ctx.event("scope", "validation", f"Dropped {len(dropped)} reference(s) not in the graph", {"dropped": dropped})
        ctx.done("scope", dropped=dropped)
        imp = _run_impact(ctx, scope)
        return ok({"dropped": dropped, "impact": _brief(imp)})

    @tool("record_plan", "Record the implementation plan (ordered steps citing node ids, existing files edited, new "
          "files, new endpoints, requirement ids). Returns warnings: files outside the impact analysis and existing "
          "classes the steps name without listing their file. If a named class is really edited, add its path to the "
          "step and record the plan again.", stages.PLAN_SCHEMA)
    async def record_plan(args):
        scope = ctx.run.get("scope")
        if not scope:
            return err("record_scope first")
        add_ids = {a["id"] for a in scope["additions"]}
        impact = ctx.run["impact"]
        seeds = scope["seeds"]
        impact_files = set(impact["files"]) | {g.nodes[s["node_id"]].file for s in seeds if g.nodes[s["node_id"]].file}
        plan, dropped, raw = stages.validate_plan(args, g, add_ids, impact_files)
        mods = {s["module"] for s in impact["services"]}
        warnings, extra = [], []
        for w in raw:
            kind = classify_outside_file(g, w["file"], mods)
            if kind == "expand":
                extra += [s for s in seeds_for_file(g, w["file"], w["step"])
                          if s["node_id"] not in {x["node_id"] for x in seeds + extra}]
            elif kind == "outside":
                warnings.append(w)
        warnings += stages.duplicate_test_files(g, plan)
        if extra:
            scope["seeds"] += extra
            before = impact["counts"]["components"]
            impact = _run_impact(ctx, scope, quiet=True)
            ctx.event("plan", "graph", "Impact expanded: the plan also edits " + ", ".join(
                f"{g.nodes[x['node_id']].name} ({x['reason']})" for x in extra)
                + f"; {impact['counts']['components'] - before:+d} components", {"highlight": [x["node_id"] for x in extra]})
        known = {s["node_id"] for s in scope["seeds"]} | {c["id"] for c in impact["components"]}
        mentioned = mentioned_classes(g, plan, {s["module"] for s in impact["services"]}, known)
        ctx.run["plan"], ctx.run["plan_warnings"] = plan, warnings
        ctx.event("plan", "llm", f"Implementation plan recorded: {len(plan['steps'])} steps",
                  {"new": [f"new:{a}" for a in add_ids]})
        for w in warnings:
            ctx.event("plan", "warning", f"Step {w['step']} {w['warning']}: {w['file']}", w)
        ctx.done("plan", dropped=dropped, expanded_seeds=[x["node_id"] for x in extra])
        ctx.artifact("technical-design", "draft")
        return ok({"dropped": dropped, "warnings": warnings, "auto_added_to_analysis": [x["node_id"] for x in extra],
                   "named_but_not_analysed": [{"node_id": c, "file": g.nodes[c].file, "step": n} for c, n in mentioned],
                   "impact_counts": impact["counts"]})

    @tool("test_intelligence", "Deterministic test intelligence for the recorded impact: existing test classes and "
          "what they test or mock, tests to update and rerun, missing tests by priority, test patterns, baseline "
          "results and test classes that are already broken.", {})
    async def test_intelligence(args):
        if not ctx.run.get("impact"):
            return err("record_scope first")
        return ok(_test_intel(ctx))

    @tool("record_test_plan", "Record the test plan: cases (level, target node or new:<addition>, existing test class "
          "to extend, given/when/then, requirement ids), existing tests to rerun, what is not covered. Cases aimed "
          "at a new class are moved into the existing test class of their target.", stages.TESTPLAN_SCHEMA)
    async def record_test_plan(args):
        scope = ctx.run.get("scope")
        if not scope or not ctx.run.get("plan"):
            return err("record_scope and record_plan first")
        add_ids = {a["id"] for a in scope["additions"]}
        tp, dropped = stages.validate_testplan(args, g, add_ids, {a["id"]: a["parent_node_id"] for a in scope["additions"]})
        ctx.run["test_plan"] = tp
        ctx.run["test_intel"] = _test_intel(ctx)
        if tp["redirected"]:
            ctx.event("test_plan", "validation", f"{len(tp['redirected'])} test case(s) moved into existing test classes",
                      {"redirected": tp["redirected"]})
        ms = ctx.run["impact"]["tests"]["missing"]
        ctx.event("test_plan", "llm", f"{len(tp['cases'])} test cases planned; {len(tp['rerun'])} existing tests to rerun",
                  {"tests": [x["id"] for x in ctx.run["impact"]["tests"]["update"] + ctx.run["impact"]["tests"]["rerun"]][:60]})
        if ms:
            p1 = [m for m in ms if m["priority"] == "P1"]
            ctx.event("test_plan", "warning", f"{len(p1)} method(s) on the change path have no direct test ({len(ms)} affected in total)",
                      {"untested": [m["id"] for m in p1] or [m["id"] for m in ms[:10]]})
        ctx.done("test_plan", dropped=dropped)
        ctx.artifact("test-strategy", "draft")
        return ok({"dropped": dropped, "redirected": tp["redirected"], "cases": len(tp["cases"]),
                   "document": "test-strategy.md (draft); it now needs a review"})

    @tool("validate_ticket", "Validation agent: record whether the work item is clear enough to build. List questions "
          "(blocking = cannot proceed safely without an answer) and assumptions. If there are unanswered blocking "
          "questions the run PAUSES and the human answers them in Backstage; then stop and end your turn.",
          {"type": "object", "properties": {
              "verdict": {"type": "string", "enum": ["clear", "needs_answers"]},
              "questions": {"type": "array", "maxItems": 6, "items": {"type": "object", "properties": {
                  "id": {"type": "string"}, "question": {"type": "string", "maxLength": 300},
                  "blocking": {"type": "boolean"}}, "required": ["id", "question", "blocking"]}},
              "assumptions": {"type": "array", "maxItems": 6, "items": {"type": "string", "maxLength": 240}}},
           "required": ["verdict", "questions", "assumptions"]})
    async def validate_ticket(args):
        answered = ctx.run.get("clarifications") or {}
        ctx.run["validation"] = args
        open_blocking = [q for q in args["questions"] if q["blocking"] and q["id"] not in answered]
        ctx.artifact("validation", "approved" if not open_blocking else "waiting")
        if open_blocking:
            ctx.run["pause_for_answers"] = [q["id"] for q in open_blocking]
            ctx.event("requirements", "question", f"Validation agent needs answers to {len(open_blocking)} question(s) "
                      "before continuing", {"questions": open_blocking})
            return ok("PAUSED: the human will answer the blocking questions in Backstage. End your turn now; you will be "
                      "resumed with the answers.")
        ctx.run.pop("pause_for_answers", None)
        ctx.event("requirements", "agent", f"Validation: ticket is {'clear' if args['verdict'] == 'clear' else 'answered'}"
                  f"; {len(args['assumptions'])} assumption(s)", {})
        return ok({"status": "validated", "answers": answered})

    @tool("read_artifact", "Read one hand-off document (validation, functional-spec, technical-design, test-strategy) "
          "with its earlier reviews.",
          {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]})
    async def read_artifact(args):
        art = (ctx.run.get("artifacts") or {}).get(args["name"])
        if not art:
            return err(f"no document {args['name']} yet")
        return ok({"content": art["content"], "status": art.get("status"), "reviews": art.get("reviews", [])})

    @tool("record_review", "Reviewer: judge one document against the acceptance contract and the code. verdict APPROVED, "
          "or REJECTED with specific issues (each naming the contract id or plan step and what is wrong). At most 2 "
          "rounds per document; after a second rejection the document goes to the human with the open issues.",
          {"type": "object", "properties": {
              "document": {"type": "string", "enum": REVIEWED_DOCS},
              "verdict": {"type": "string", "enum": ["APPROVED", "REJECTED"]},
              "issues": {"type": "array", "maxItems": 8, "items": {"type": "string", "maxLength": 300}}},
           "required": ["document", "verdict", "issues"]})
    async def record_review(args):
        art = (ctx.run.get("artifacts") or {}).get(args["document"])
        if not art:
            return err(f"{args['document']} has not been written yet")
        rnd = len(art["reviews"]) + 1
        if rnd > A.MAX_REVIEW_ROUNDS:
            return err(f"{args['document']} already had {A.MAX_REVIEW_ROUNDS} review rounds")
        art["reviews"].append({"round": rnd, "verdict": args["verdict"], "issues": args["issues"]})
        if args["verdict"] == "APPROVED":
            status, nxt = "approved", "approved; move on"
        elif rnd >= A.MAX_REVIEW_ROUNDS:
            status, nxt = "open-issues", "rejected twice: the open issues go to the human approver; move on"
        else:
            status, nxt = "rejected", "send these issues to the author, who must fix them and record again"
        ctx.artifact(args["document"], status)
        stage = {"functional-spec": "requirements", "technical-design": "plan", "test-strategy": "test_plan"}[args["document"]]
        ctx.event(stage, "review", f"Reviewer: {args['document']} round {rnd} → {args['verdict']}"
                  + (f": {'; '.join(args['issues'])[:200]}" if args["issues"] else ""), {"issues": args["issues"]})
        return ok({"round": rnd, "status": status, "next": nxt})

    @tool("finish_analysis", "Finish the analysis and hand it to a human for approval. Computes the risk score. Call "
          "this once, after requirements, scope, plan and test plan are recorded.",
          {"type": "object", "properties": {"summary": {"type": "string", "description": "two or three sentences for the reviewer"}},
           "required": ["summary"]})
    async def finish_analysis(args):
        missing = [k for k in ("requirements", "scope", "plan", "test_plan") if not ctx.run.get(k)]
        if missing:
            return err("record these first: " + ", ".join(missing))
        unreviewed = [n for n in REVIEWED_DOCS if not (ctx.run.get("artifacts", {}).get(n) or {}).get("reviews")]
        if unreviewed:
            return err("have the reviewer review these documents first: " + ", ".join(unreviewed))
        base_ci = None
        if ctx.ci_status_fn and ctx.run.get("snapshot"):
            base_ci = ctx.ci_status_fn(ctx.run["snapshot"]["commit"])
            ctx.run["base_ci"] = base_ci
        ctx.run["risk"] = risk_score(g, ctx.run["impact"], ctx.run["plan"], ctx.store.baselines(), base_ci)
        ctx.run["analysis_summary"] = args["summary"]
        r = ctx.run["risk"]
        ctx.event("risk", "risk", f"Change risk {r['level']} ({r['score']}/100)", {"reasons": r["reasons"]})
        ctx.done("risk")
        ctx.run["analysis_finished"] = True
        return ok({"risk": {"score": r["score"], "level": r["level"]}, "status": "handed to human approval"})

    return [get_ticket, glossary, search_graph, node_details, read_source, endpoints, facts, impact,
            validate_ticket, record_requirements, record_scope, record_plan, test_intelligence, record_test_plan,
            read_artifact, record_review, finish_analysis]


def _run_impact(ctx: AnalysisContext, scope: dict, quiet: bool = False) -> dict:
    g = ctx.g
    seeds = [Seed(s["node_id"], s["change"], s["reason"]) for s in scope["seeds"]]
    imp = add_new_dependencies(g, analyze(g, seeds), scope)
    ctx.run["impact"] = imp
    if not quiet:
        c = imp["counts"]
        ctx.event("impact", "graph", f"{c['components']} affected components identified ({c['high']} high, "
                  f"{c['medium']} medium, {c['low']} low) in {c['services']} service(s)",
                  {"highlight": [x["id"] for x in imp["components"]], "counts": c})
        for d in imp.get("new_dependencies", []):
            ctx.event("impact", "graph", f"New dependency: {d['addition']} ({d['from_module']}) will call "
                      f"{g.nodes[d['target']].name} in {d['to_module']}", {"highlight": [d["target"]]})
        for v in imp.get("boundary_violations", []):
            ctx.event("impact", "warning", f"Service boundary: {v['addition']} would use {g.nodes[v['target']].name}, "
                      f"internal to {v['to_module']}", {"highlight": [v["target"]], **v})
        if imp["contract_warnings"]:
            ctx.event("impact", "warning", f"{len(imp['contract_warnings'])} HTTP call(s) in affected services do not "
                      "match any endpoint of the target service", {"warnings": imp["contract_warnings"]})
        ctx.done("impact")
    return imp


def _brief(r: dict) -> dict:
    return {
        "counts": r["counts"],
        "components": [{"id": c["id"], "level": c["level"], "why": c["explanation"][:220]} for c in r["components"][:30]],
        "services": [{k: s.get(k) for k in ("module", "level", "cross_service", "new_dependency")} for s in r["services"]],
        "endpoints": [e["name"] for e in r["endpoints"]],
        "tables": [t["name"] for t in r["tables"]],
        "files": r["files"][:40],
        "new_dependencies": r.get("new_dependencies", []),
        "boundary_violations": r.get("boundary_violations", []),
        "contract_warnings": r["contract_warnings"],
        "tests_to_update": [t["name"] for t in r["tests"]["update"]][:20],
        "missing_tests": [{"name": m["name"], "priority": m["priority"]} for m in r["tests"]["missing"][:20]],
    }


def _test_intel(ctx: AnalysisContext) -> dict:
    g, impact = ctx.g, ctx.run["impact"]
    mods = {s["module"] for s in impact["services"]}
    test_classes = []
    for n in g.nodes.values():
        if n.kind == "test" and n.module in mods:
            test_classes.append({"id": n.id, "name": n.name, "module": n.module, "test_type": n.attrs.get("test_type"),
                                 "tests": sorted({g.nodes[e.dst].name for e in g.out.get(n.id, []) if e.kind == "TESTS"
                                                  and g.nodes[e.dst].kind == "class"}),
                                 "mocks": sorted({g.nodes[e.dst].name for e in g.out.get(n.id, []) if e.kind == "MOCKS"})})
    base = {b["module"]: b for b in ctx.store.baselines() if b["module"] in mods}
    broken = {}
    for m, b in base.items():
        per = {}
        for r in b["results"]:
            c = per.setdefault(r["class"].split(".")[-1], [0, 0])
            c[0] += r["status"] in ("failed", "error")
            c[1] += 1
        broken.update({k: f"{v[0]} of {v[1]} failing before any change" for k, v in per.items() if v[0]})
    t = impact["tests"]
    return {"test_classes": test_classes,
            "tests_to_update": [{k: x[k] for k in ("id", "name", "why")} for x in t["update"]],
            "tests_to_rerun": [{k: x[k] for k in ("id", "name")} for x in t["rerun"][:40]],
            "missing_tests": [{k: x[k] for k in ("id", "name", "priority", "coverage")} for x in t["missing"][:25]],
            "baseline": {m: b["summary"] for m, b in base.items()},
            "broken_test_classes": broken}


def analysis_server(ctx: AnalysisContext):
    tools = build_analysis_tools(ctx)
    return create_sdk_mcp_server("ci", tools=tools), tools
