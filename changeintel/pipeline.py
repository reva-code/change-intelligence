"""Change pipeline orchestration (Phase 1: analysis up to the human approval gate).

ticket → requirements (LLM) → retrieval (deterministic) → scope (LLM, validated) → impact
(deterministic) → plan (LLM, validated) → test plan (deterministic intel + LLM) → risk
(deterministic) → human approval.

Every stage writes timeline events. Events carry the node ids they light up so the UI can animate
exactly what the system did, in order.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import traceback
import uuid
from collections import defaultdict
from pathlib import Path

from . import stages
from .impact import Seed, analyze, component_of, coverage
from .llm import LLM
from .retrieval import Index, class_outline, class_source, domain_glossary, endpoint_catalog, snippet
from .facts import existing_callers, module_facts
from .risk import score as risk_score
from .store import Graph, Store

def addition_module(g: Graph, scope: dict, add_id: str, _seen=None) -> str | None:
    adds = {a["id"]: a for a in scope["additions"]}
    seen = _seen or set()
    a = adds.get(add_id)
    if a is None or add_id in seen:
        return None
    seen.add(add_id)
    p = a["parent_node_id"]
    if p in g.nodes:
        return g.nodes[p].module or g.nodes[p].name.removeprefix("module:")
    return addition_module(g, scope, p, seen)


def add_new_dependencies(g: Graph, impact: dict, scope: dict) -> dict:
    """Planned additions that call into another service are new cross-service dependencies: the
    target is not changed, but it becomes a runtime dependency of the change (availability, contract)."""
    deps, violations = [], []
    for a in scope["additions"]:
        src_mod = addition_module(g, scope, a["id"])
        for u in a["uses_node_ids"]:
            n = g.nodes.get(u)
            if n is None or not n.module or n.module == src_mod:
                continue
            rec = {"addition": a["id"], "from_module": src_mod, "target": u, "to_module": n.module, "kind": n.kind}
            if n.kind in ("endpoint", "event"):
                deps.append(rec)          # crossing the boundary through its public API / events
            elif not _maven_dep(g, src_mod, n.module):
                rec["why"] = (f"{n.name} is internal to {n.module}; {src_mod} has no Maven dependency on it, "
                              f"so it cannot be imported. Use {n.module}'s HTTP API or a local DTO/constant.")
                violations.append(rec)
    impact["new_dependencies"] = deps
    impact["boundary_violations"] = violations
    known = {s["module"] for s in impact["services"]}
    for mod in dict.fromkeys(d["to_module"] for d in deps):
        if mod not in known:
            impact["services"].append({"module": mod, "score": 0.5, "level": "MEDIUM", "impacted_nodes": 0,
                                       "cross_service": True, "new_dependency": True, "id": f"module:{mod}"})
        else:
            next(s for s in impact["services"] if s["module"] == mod)["new_dependency"] = True
    impact["counts"]["services"] = len(impact["services"])
    impact["counts"]["cross_service"] = sum(1 for s in impact["services"] if s["cross_service"])
    impact["counts"]["new_dependencies"] = len(deps)
    impact["counts"]["boundary_violations"] = len(violations)
    return impact


def _maven_dep(g: Graph, src: str | None, dst: str) -> bool:
    return any(e.kind == "DEPENDS_ON" and e.dst == f"module:{dst}" for e in g.out.get(f"module:{src}", []))


def classify_outside_file(g: Graph, path: str, impacted_modules: set[str]) -> str:
    """Why is a plan-edited file outside the impact set? -> 'in-scope' | 'expand' | 'outside'."""
    n = g.nodes.get(f"file:{path}")
    if n is None:
        return "outside"
    role = n.attrs.get("role")
    if n.module in impacted_modules and role in ("test", "config", "migration", "build"):
        return "in-scope"        # a changed module's own tests/config/migrations/pom are part of the change
    if role == "source":
        return "expand"          # production code the plan edits but the scope missed: analyse it too
    return "outside"


MENTION_STOP = {"Product", "Service", "Controller", "Dto", "Test", "Application"}


MENTION_STOP = {"Product", "Service", "Controller", "Dto", "Test", "Application"}


def mentioned_classes(g: Graph, plan: dict, modules: set[str], known: set[str]) -> list[tuple[str, int]]:
    """Existing classes a plan step names but does not list among its files, and that are not analysed yet.
    Recall-oriented: the plan-review pass sees their source and confirms which ones a step really edits.
    Distinctive names only (CamelCase, 2+ words); ambiguous names resolve to the module of the step's files."""
    index: dict[str, list[str]] = {}
    for n in g.nodes.values():
        if n.kind == "class" and n.module in modules and "." not in n.name and not n.attrs.get("generated") \
                and len(re.findall(r"[A-Z][a-z0-9]+", n.name)) >= 2 and n.name not in MENTION_STOP:
            index.setdefault(n.name, []).append(n.id)
    out, seen = [], set(known)
    for st in plan["steps"]:
        listed = set(st["files"]) | set(st["new_files"])
        step_mods = {f.split("/", 1)[0] for f in listed}
        for name in sorted(set(re.findall(r"\b[A-Z][A-Za-z0-9]+\b", f"{st['title']} {st['description']}"))):
            cands = index.get(name, [])
            if len(cands) > 1 and step_mods:
                cands = [c for c in cands if g.nodes[c].module in step_mods] or cands
            if len(cands) != 1:
                continue
            cid = cands[0]
            if cid not in seen and g.nodes[cid].file not in listed:
                seen.add(cid)
                out.append((cid, st["n"]))
    return out


def seeds_for_file(g: Graph, path: str, step: int) -> list[dict]:
    out = []
    for cid in g.children(f"file:{path}"):
        c = g.nodes[cid]
        if c.kind != "class":
            continue
        change = "schema" if c.attrs.get("stereotype") in ("dto", "entity", "model") else "modify"
        out.append({"node_id": cid, "change": change, "reason": f"edited by plan step {step}",
                    "requirement_ids": [], "source": "plan"})
    return out


# Stages whose result is reused when the exact same input (work item content + graph-derived context) is seen
# again. Later stages always run fresh: they are where a second opinion is most useful.
REUSE_STAGES = {"requirements", "scope"}
ANALYSIS_BUDGET_USD = float(__import__("os").environ.get("CI_ANALYSIS_BUDGET_USD", "1.0"))

STAGES = ["ticket", "requirements", "retrieval", "scope", "impact", "plan", "test_plan", "risk", "approval"]
PHASE2_STAGES = ["branch", "baseline", "implementation", "testing", "repair", "graph_update", "pull_request",
                 "ticket_update"]


class Pipeline:
    def __init__(self, store: Store, llm: LLM, boards, repo_root: Path, repo_slug: str, blob_url=None):
        self.store, self.llm, self.boards = store, llm, boards
        self.repo_root, self.repo_slug = repo_root, repo_slug
        self.blob_url = blob_url or (lambda path, line=None: None)
        self._threads: dict[str, threading.Thread] = {}
        self.ci_status_fn = None   # sha -> CI status dict (set by the API context; tests leave it off)

    # ── public ─────────────────────────────────────────────────
    def _llm(self, run: dict, stage: str, system: str, prompt: str, schema: dict) -> tuple[dict, dict]:
        model = getattr(self.llm, "model_for", lambda s: type(self.llm).__name__)(stage)
        key = hashlib.sha256(json.dumps([stage, model, system, prompt, schema], sort_keys=True).encode()).hexdigest()
        if stage in REUSE_STAGES and not run.get("fresh"):
            hit = self.store.cache_get(key)
            if hit:
                return hit["output"], {**hit["meta"], "cached": True, "from_run": hit["run_id"], "duration_s": 0,
                                       "cost_usd": 0, "original_duration_s": hit["meta"].get("duration_s")}
        from .llm import STAGE_BUDGET, BudgetExceeded
        spent = run.setdefault("llm_cost_usd", 0.0)
        budget = run.get("budget_usd", ANALYSIS_BUDGET_USD)
        if spent + STAGE_BUDGET.get(stage, 0.25) * 0.5 > budget:   # expected spend is well under the cap
            raise BudgetExceeded(f"run budget ${budget:.2f} would be exceeded before {stage} (spent ${spent:.2f})")
        out, meta = self.llm.structured(stage, system, prompt, schema)
        run["llm_cost_usd"] = round(spent + (meta.get("cost_usd") or 0), 4)
        if stage in REUSE_STAGES:
            self.store.cache_put(key, stage, run["id"], out, meta)
        return out, meta

    def start(self, ticket_id: int, background: bool = True, fresh: bool = False) -> dict:
        snap = self.store.latest_snapshot(self.repo_slug)
        run = {"id": uuid.uuid4().hex[:10], "ticket_id": str(ticket_id), "title": None, "state": "running",
               "stage": "ticket", "created_at": time.time(), "fresh": fresh,
               "snapshot": {"id": snap["id"], "commit": snap["commit_sha"]} if snap else None,
               "stages": {s: {"status": "pending"} for s in STAGES + PHASE2_STAGES},
               "gates": [{"gate": "analysis", "status": "pending"}, {"gate": "implementation", "status": "locked"}]}
        for s in PHASE2_STAGES:
            run["stages"][s]["status"] = "phase2"
        self.store.save_run(run)
        if background:
            t = threading.Thread(target=self._run, args=(run,), daemon=True)
            self._threads[run["id"]] = t
            t.start()
        else:
            self._run(run)
        return self.store.get_run(run["id"])

    def decide(self, run_id: str, gate: str, decision: str, actor: str | None, comment: str | None,
               post_to_ticket: bool = False) -> dict:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        g = next((x for x in run["gates"] if x["gate"] == gate), None)
        if g is None or g["status"] != "pending" or run["state"] != "awaiting_approval":
            raise ValueError(f"gate {gate} is not awaiting a decision")
        g.update({"status": decision, "decided_by": actor, "comment": comment, "decided_at": time.time()})
        self.store.add_approval(run_id, gate, decision, actor, comment)
        run["stages"]["approval"].update({"status": "done" if decision == "approved" else "rejected", "finished": time.time()})
        run["state"] = "approved" if decision == "approved" else "rejected"
        self._event(run, "approval", "approval", f"{gate} {decision} by {actor or 'unknown'}" + (f": {comment}" if comment else ""),
                    {"gate": gate, "decision": decision, "actor": actor})
        if decision == "approved":
            next_gate = next((x for x in run["gates"] if x["gate"] == "implementation"), None)
            if next_gate:
                next_gate["status"] = "ready"   # a human starts implementation explicitly
        if post_to_ticket and decision == "approved":
            try:
                res = self.boards.comment(int(run["ticket_id"]), self.ticket_comment(run))
                run["ticket_comment"] = {"id": res.get("id"), "posted_at": time.time()}
                self._event(run, "approval", "ticket", f"Analysis summary posted to work item #{run['ticket_id']}")
            except Exception as e:  # report, don't hide
                self._event(run, "approval", "error", f"Could not post to the work item: {e}")
        self.store.save_run(run)
        return run

    # ── internals ──────────────────────────────────────────────
    def _event(self, run, stage, type_, message, data=None):
        return self.store.add_event(run["id"], stage, type_, message, data)

    def _stage(self, run, name):
        run["stage"] = name
        run["stages"][name].update({"status": "running", "started": time.time()})
        self.store.save_run(run)

    def _done(self, run, name, **meta):
        run["stages"][name].update({"status": "done", "finished": time.time(), **meta})
        self.store.save_run(run)

    def _run(self, run: dict) -> None:
        try:
            self._analyze(run)
        except Exception as e:
            stage = run.get("stage")
            run["stages"][stage].update({"status": "failed", "error": str(e)})
            run["state"] = "failed"
            run["error"] = {"stage": stage, "message": str(e), "trace": traceback.format_exc()[-2000:]}
            self._event(run, stage, "error", f"{stage} failed: {e}")
            self.store.save_run(run)

    def _analyze(self, run: dict) -> None:
        g = self.store.load_graph()
        # 1. ticket
        self._stage(run, "ticket")
        ticket = self.boards.get(int(run["ticket_id"]))
        run["ticket"], run["title"] = ticket, ticket["title"]
        self._event(run, "ticket", "ticket", f"Work item #{ticket['id']} received: {ticket['title']}",
                    {"state": ticket.get("state"), "priority": ticket.get("priority"), "url": ticket.get("url")})
        self._done(run, "ticket")

        # 2. requirements (LLM)
        self._stage(run, "requirements")
        glossary = domain_glossary(g)
        req, meta = self._llm(run, "requirements", stages.REQUIREMENTS_SYSTEM,
                                        stages.requirements_prompt(ticket, glossary), stages.REQUIREMENTS_SCHEMA)
        run["requirements"] = req
        self._event(run, "requirements", "llm", ("(reused: same work item and graph as run " + meta["from_run"] + ") "
                                                 if meta.get("cached") else "") + f"{len(req['requirements'])} requirements extracted; "
                    f"mapped {', '.join(m['ticket_term'] + '→' + m['code_term'] for m in req['domain_mapping'][:4])}",
                    {"meta": meta, "search_terms": req["search_terms"]})
        self._done(run, "requirements", meta=meta)

        # 3. retrieval (deterministic)
        self._stage(run, "retrieval")
        idx = Index(g)
        terms = req["search_terms"] + [m["code_term"] for m in req["domain_mapping"]] + [ticket["title"]]
        cands = idx.search(terms, limit=35)
        outline_ids = []
        for c in cands:
            cid = component_of(g, c["id"])
            if g.nodes[cid].kind == "class" and cid not in outline_ids:
                outline_ids.append(cid)
        outlines = [class_outline(g, cid, max_methods=15) for cid in outline_ids[:6]]
        run["candidates"] = cands
        self._event(run, "retrieval", "graph", f"{len(cands)} candidate nodes found across "
                    f"{len({c['module'] for c in cands if c['module']})} modules",
                    {"lit": [c["id"] for c in cands[:30]]})
        self._done(run, "retrieval", candidates=len(cands))

        # 4. scope (LLM, validated against the graph)
        self._stage(run, "scope")
        scope, meta = self._llm(run, "scope", stages.SCOPE_SYSTEM,
                                          stages.scope_prompt(req, cands, outlines, glossary, endpoint_catalog(g)),
                                          stages.SCOPE_SCHEMA)
        scope, dropped = stages.validate_scope(scope, g)
        run["scope"] = scope
        if dropped:
            self._event(run, "scope", "validation", f"Dropped {len(dropped)} reference(s) not in the graph", {"dropped": dropped})
        self._event(run, "scope", "llm", ("(reused from run " + meta["from_run"] + ") " if meta.get("cached") else "")
                    + f"{len(scope['seeds'])} existing nodes to change, {len(scope['additions'])} additions",
                    {"meta": meta, "seeds": [s["node_id"] for s in scope["seeds"]]})
        self._done(run, "scope", meta=meta, dropped=dropped)

        # 5. impact (deterministic)
        self._stage(run, "impact")
        seeds = [Seed(s["node_id"], s["change"], s["reason"]) for s in scope["seeds"]]
        impact = analyze(g, seeds)
        impact = add_new_dependencies(g, impact, scope)
        for v in impact["boundary_violations"]:
            self._event(run, "impact", "warning", f"Service boundary: {v['addition']} ({v['from_module']}) would use "
                        f"{g.nodes[v['target']].name}, which is internal to {v['to_module']}", {"highlight": [v["target"]], **v})
        for d in impact["new_dependencies"]:
            self._event(run, "impact", "graph", f"New dependency: {d['addition']} ({d['from_module']}) will call "
                        f"{g.nodes[d['target']].name} in {d['to_module']}", {"highlight": [d["target"]]})
        run["impact"] = impact
        c = impact["counts"]
        self._event(run, "impact", "graph", f"{c['components']} affected components identified "
                    f"({c['high']} high, {c['medium']} medium, {c['low']} low) in {c['services']} service(s)",
                    {"highlight": [x["id"] for x in impact["components"]], "counts": c})
        if c["cross_service"]:
            self._event(run, "impact", "graph", "Cross-service impact: " + ", ".join(
                s["module"] for s in impact["services"] if s["cross_service"]),
                {"highlight": [s["id"] for s in impact["services"] if s["cross_service"]]})
        if impact["contract_warnings"]:
            self._event(run, "impact", "warning", f"{len(impact['contract_warnings'])} HTTP call(s) in affected services "
                        "do not match any endpoint of the target service", {"warnings": impact["contract_warnings"]})
        self._done(run, "impact")

        # 6. plan (LLM, validated)
        self._stage(run, "plan")
        brief = self._impact_brief(g, impact)
        sources = self._sources(g, scope, impact)
        facts = self._module_facts(g, impact)
        run["module_facts"] = facts
        plan, meta = self._llm(run, "plan", stages.PLAN_SYSTEM,
                                         stages.plan_prompt(req, scope, brief, sources, facts), stages.PLAN_SCHEMA)
        add_ids = {a["id"] for a in scope["additions"]}
        impact_files = set(impact["files"]) | {g.nodes[s.node_id].file for s in seeds if g.nodes[s.node_id].file}
        plan, dropped, raw_warnings = stages.validate_plan(plan, g, add_ids, impact_files)
        self._event(run, "plan", "llm", f"Implementation plan generated: {len(plan['steps'])} steps",
                    {"meta": meta, "new": [f"new:{a}" for a in add_ids]})
        impacted_modules = {s["module"] for s in impact["services"]}
        warnings, extra = [], []
        for w in raw_warnings:
            kind = classify_outside_file(g, w["file"], impacted_modules)
            if kind == "expand":
                extra += [s for s in seeds_for_file(g, w["file"], w["step"])
                          if s["node_id"] not in {x.node_id for x in seeds} | {x["node_id"] for x in extra}]
            elif kind == "outside":
                warnings.append(w)
        before = impact["counts"]["components"]

        def reanalyse(new_seeds: list[dict]):
            nonlocal impact
            scope["seeds"] += new_seeds
            seeds.extend(Seed(x["node_id"], x["change"], x["reason"]) for x in new_seeds)
            impact = add_new_dependencies(g, analyze(g, seeds), scope)
            run["impact"], run["scope"] = impact, scope

        if extra:
            reanalyse(extra)
            self._event(run, "plan", "graph", "Impact expanded: the plan also edits "
                        + ", ".join(f"{g.nodes[x['node_id']].name} ({x['reason']})" for x in extra)
                        + f"; now {impact['counts']['components']} components in {impact['counts']['services']} service(s)",
                        {"highlight": [x["node_id"] for x in extra], "counts": impact["counts"]})
        known = {x.node_id for x in seeds} | {c["id"] for c in impact["components"]}
        mentioned = mentioned_classes(g, plan, {sv["module"] for sv in impact["services"]}, known)
        confirmed: list[dict] = []
        if extra or mentioned:
            exp = [{"node_id": x["node_id"], "name": g.nodes[x["node_id"]].name, "file": g.nodes[x["node_id"]].file,
                    "status": "analysed (the plan lists its file)", "reason": x["reason"]} for x in extra]
            exp += [{"node_id": cid, "name": g.nodes[cid].name, "file": g.nodes[cid].file, "named_in_step": n,
                     "status": "named in the plan but NOT analysed: add its path to the step's files only if the step edits it"}
                    for cid, n in mentioned]
            srcs = {}
            for cid in [x["node_id"] for x in extra] + [cid for cid, _ in mentioned][:8]:
                nd = g.nodes[cid]
                if nd.file and nd.file not in srcs:
                    srcs[nd.file] = class_source(self.repo_root, g, cid, max_lines=160)
            delta = {"components_before": before, "components_after": impact["counts"]["components"],
                     "services": [sv["module"] for sv in impact["services"]],
                     "high_components": [c["name"] for c in impact["components"] if c["level"] == "HIGH"][:25]}
            review, rmeta = self._llm(run, "plan_review", stages.PLAN_REVIEW_SYSTEM,
                                                stages.plan_review_prompt(plan, exp, delta, srcs, self._module_facts(g, impact)),
                                                stages.PLAN_REVIEW_SCHEMA)
            plan, summary = stages.apply_plan_review(plan, review, g)
            edited = {f for st in plan["steps"] for f in st["files"]}
            for cid, n in mentioned:
                nd = g.nodes[cid]
                if nd.file in edited:
                    confirmed.append({"node_id": cid, "change": "schema" if nd.attrs.get("stereotype") in ("dto", "entity", "model")
                                      else "modify", "reason": f"named in plan step {n}, edit confirmed by plan review",
                                      "requirement_ids": [], "source": "plan"})
            if confirmed:
                reanalyse(confirmed)
            run["plan_review"] = {**summary, "meta": rmeta, "mentioned": [cid for cid, _ in mentioned],
                                  "confirmed": [x["node_id"] for x in confirmed]}
            dq = len(summary["questions_before"]) - len(summary["questions_after"])
            self._event(run, "plan", "llm", f"Plan reviewed against the real source: {len(summary['steps_updated'])} step(s) "
                        f"updated, {len(confirmed)} of {len(mentioned)} named class(es) confirmed as edited, "
                        f"{dq:+d} reviewer question(s) ({len(summary['questions_after'])} left), {summary['risks_added']} risk(s) added",
                        {"meta": rmeta, "highlight": [x["node_id"] for x in extra + confirmed]})
            if confirmed:
                self._event(run, "plan", "graph", "Impact expanded: " + ", ".join(
                    f"{g.nodes[x['node_id']].name} ({x['reason']})" for x in confirmed)
                    + f"; now {impact['counts']['components']} components in {impact['counts']['services']} service(s)",
                    {"highlight": [x["node_id"] for x in confirmed], "counts": impact["counts"]})
        for d in stages.duplicate_test_files(g, plan):
            warnings.append(d)
        run["plan"], run["plan_warnings"] = plan, warnings
        for w in warnings:
            self._event(run, "plan", "warning", f"Step {w['step']} {w['warning']}: {w['file']}", w)
        self._done(run, "plan", meta=meta, dropped=dropped, expanded_seeds=[x["node_id"] for x in extra + confirmed])

        # 7. test plan
        self._stage(run, "test_plan")
        intel = self._test_intel(g, impact)
        run["test_intel"] = intel
        tp, meta = self._llm(run, "test_plan", stages.TESTPLAN_SYSTEM,
                                       stages.testplan_prompt(req, scope, plan, intel), stages.TESTPLAN_SCHEMA)
        tp, dropped = stages.validate_testplan(tp, g, add_ids, {a["id"]: a["parent_node_id"] for a in scope["additions"]})
        if tp["redirected"]:
            self._event(run, "test_plan", "validation", f"{len(tp['redirected'])} test case(s) moved into existing test "
                        "classes instead of new ones", {"redirected": tp["redirected"], "tests": [r["to"] for r in tp["redirected"]]})
        run["test_plan"] = tp
        by_level = defaultdict(int)
        for case in tp["cases"]:
            by_level[case["level"]] += 1
        self._event(run, "test_plan", "llm", f"{len(tp['cases'])} test cases planned ("
                    + ", ".join(f"{v} {k}" for k, v in by_level.items()) + f"); {len(tp['rerun'])} existing tests to rerun",
                    {"meta": meta, "tests": [x["id"] for x in impact["tests"]["update"] + impact["tests"]["rerun"]][:60]})
        if impact["tests"]["missing"]:
            ms = impact["tests"]["missing"]
            p1 = [m for m in ms if m["priority"] == "P1"]
            self._event(run, "test_plan", "warning", f"{len(p1)} method(s) on the change path have no direct test "
                        f"({len(ms)} affected in total, in {len(impact['tests']['missing_groups'])} classes)",
                        {"untested": [m["id"] for m in p1] or [m["id"] for m in ms[:10]]})
        self._done(run, "test_plan", meta=meta, dropped=dropped)

        # 8. risk (deterministic)
        self._stage(run, "risk")
        base_ci = None
        if self.ci_status_fn and run.get("snapshot"):
            base_ci = self.ci_status_fn(run["snapshot"]["commit"])
            run["base_ci"] = base_ci
            if base_ci.get("state") == "failure":
                self._event(run, "risk", "warning", "CI is already failing on the analysed commit ("
                            f"{base_ci.get('source')}): {(base_ci.get('errors') or ['see CI'])[0][:200]}", base_ci)
        run["risk"] = risk_score(g, impact, plan, self.store.baselines(), base_ci)
        self._event(run, "risk", "risk", f"Change risk {run['risk']['level']} ({run['risk']['score']}/100)",
                    {"reasons": run["risk"]["reasons"]})
        self._done(run, "risk")

        # 9. gate
        self._stage(run, "approval")
        run["state"] = "awaiting_approval"
        self._event(run, "approval", "gate", "Waiting for human approval of the analysis and plan")
        self.store.save_run(run)

    # ── context builders ───────────────────────────────────────
    def _impact_brief(self, g: Graph, impact: dict) -> dict:
        return {
            "counts": impact["counts"],
            "components": [{"id": c["id"], "name": c["name"], "module": c["module"], "level": c["level"],
                            "file": c["file"], "why": c["explanation"]} for c in impact["components"][:35]],
            "services": impact["services"],
            "endpoints": [{"id": e["id"], "name": e["name"], "level": e["level"]} for e in impact["endpoints"]],
            "tables": [t["name"] for t in impact["tables"]],
            "events": [e["name"] for e in impact["events"]],
            "contract_warnings": impact["contract_warnings"],
            "new_dependencies": impact.get("new_dependencies", []),
            "boundary_violations": impact.get("boundary_violations", []),
            "missing_tests": [m["name"] for m in impact["tests"]["missing"][:20]],
        }

    def _module_facts(self, g: Graph, impact: dict) -> dict:
        mods = [s["module"] for s in impact["services"]]
        return {
            "modules": [module_facts(g, self.repo_root, m) for m in mods],
            "how_other_services_call_new_dependencies": {
                m: existing_callers(g, m) for m in dict.fromkeys(d["to_module"] for d in impact.get("new_dependencies", []))},
            "boundary_violations": impact.get("boundary_violations", []),
        }

    def _sources(self, g: Graph, scope: dict, impact: dict, budget_lines: int = 500) -> dict[str, str]:
        order = []
        for s in scope["seeds"]:
            order.append(component_of(g, s["node_id"]))
        for a in scope["additions"]:
            if a["parent_node_id"] in g.nodes:
                order.append(component_of(g, a["parent_node_id"]))
            order += [component_of(g, u) for u in a["uses_node_ids"] if u in g.nodes]
        order += [c["id"] for c in impact["components"] if c["level"] == "HIGH"]
        out, used = {}, 0
        for cid in dict.fromkeys(order):
            n = g.nodes.get(cid)
            if not n or n.kind != "class" or not n.file or n.file in out:
                continue
            code = class_source(self.repo_root, g, cid, max_lines=220)
            lines = code.count("\n") + 1
            if used + lines > budget_lines:
                continue
            out[n.file] = code
            used += lines
        return out

    def _test_intel(self, g: Graph, impact: dict) -> dict:
        modules = {s["module"] for s in impact["services"]}
        test_classes = []
        for n in g.nodes.values():
            if n.kind == "test" and n.module in modules:
                test_classes.append({
                    "id": n.id, "name": n.name, "module": n.module, "file": n.file, "test_type": n.attrs.get("test_type"),
                    "annotations": n.attrs.get("annotations"),
                    "tests": sorted({g.nodes[e.dst].name for e in g.out.get(n.id, []) if e.kind == "TESTS"
                                     and g.nodes[e.dst].kind == "class"}),
                    "mocks": sorted({g.nodes[e.dst].name for e in g.out.get(n.id, []) if e.kind == "MOCKS"}),
                    "methods": len(g.children(n.id)),
                })
        patterns = {}
        for t in impact["tests"]["update"] + impact["tests"]["rerun"]:
            tt = t.get("test_type") or "unit"
            if tt in patterns:
                continue
            n = g.nodes[t["id"]]
            patterns[tt] = {"example": t["id"], "code": snippet(self.repo_root, n.file, n.line_start, n.line_end, 30)}
        baselines = {b["module"]: b["summary"] for b in self.store.baselines() if b["module"] in modules}
        failing = {b["module"]: [f"{r['class'].split('.')[-1]}.{r['name']}" for r in b["results"]
                                 if r["status"] in ("failed", "error")][:25]
                   for b in self.store.baselines() if b["module"] in modules}
        return {
            "test_classes": test_classes,
            "tests_to_update": [{k: t[k] for k in ("id", "name", "why")} for t in impact["tests"]["update"]],
            "tests_to_rerun": [{k: t[k] for k in ("id", "name", "why")} for t in impact["tests"]["rerun"][:40]],
            "missing_tests": [{k: m[k] for k in ("id", "name", "level", "coverage")} for m in impact["tests"]["missing"][:25]],
            "patterns": patterns,
            "baseline": baselines,
            "baseline_failures": failing,
        }

    def ticket_comment(self, run: dict) -> str:
        r, i, p = run["risk"], run["impact"]["counts"], run["plan"]
        steps = "".join(f"<li>{s['title']}</li>" for s in p["steps"])
        reasons = "".join(f"<li>{x}</li>" for x in r["reasons"][:6])
        return (f"<p><b>Change intelligence analysis</b> (approved by {run['gates'][0].get('decided_by') or 'reviewer'})</p>"
                f"<p>Risk: <b>{r['level']}</b> ({r['score']}/100) · {i['components']} affected components · "
                f"{i['files']} files · {len(run['test_plan']['cases'])} planned tests · {i['missing_tests']} test gaps</p>"
                f"<p>Why:</p><ul>{reasons}</ul><p>Plan:</p><ol>{steps}</ol>")


# ── visualization graph for a run ──────────────────────────────────────
STAGE_ORDER = {s: i for i, s in enumerate(STAGES)}


def run_graph(g: Graph, run: dict, blob_url=None) -> dict:
    """Component-level graph for the ticket view: what the UI renders and animates."""
    nodes: dict[str, dict] = {}
    edges: dict[tuple, dict] = {}
    blob_url = blob_url or (lambda p, l=None: None)
    impact = run.get("impact") or {}
    scope = run.get("scope") or {}
    tid = f"ticket:{run['ticket_id']}"

    def add(nid, stage, status, **extra):
        n = g.nodes.get(nid)
        if nid in nodes:
            cur = nodes[nid]
            if STAGE_ORDER.get(stage, 99) < STAGE_ORDER.get(cur["stage"], 99):
                cur["stage"] = stage
            rank = ["context", "considered", "test", "impacted", "modified", "new"]
            if rank.index(status) > rank.index(cur["status"]):
                cur["status"] = status
            cur.update({k: v for k, v in extra.items() if v is not None})
            return cur
        rec = {"id": nid, "label": extra.pop("label", None) or (n.name if n else nid), "kind": extra.pop("kind", None) or (n.kind if n else "new"),
               "module": n.module if n else extra.pop("module", None), "file": n.file if n else None,
               "line": n.line_start if n else None, "stereotype": n.attrs.get("stereotype") if n else None,
               "status": status, "stage": stage, "level": None, "score": None, "untested": 0,
               "url": blob_url(n.file, n.line_start) if n and n.file else None}
        rec.update(extra)
        nodes[nid] = rec
        return rec

    def link(src, dst, kind, stage, **extra):
        if src == dst or src not in nodes or dst not in nodes:
            return
        k = (src, dst, kind)
        if k in edges:
            edges[k]["count"] += 1
            return
        edges[k] = {"id": "|".join(k), "source": src, "target": dst, "kind": kind, "stage": stage, "count": 1, **extra}

    if run.get("ticket"):
        add(tid, "ticket", "new", label=f"#{run['ticket_id']} {run['ticket']['title']}", kind="ticket",
            url=run["ticket"].get("url"))
        nodes[tid]["status"] = "ticket"

    for c in (run.get("candidates") or [])[:20]:
        cid = component_of(g, c["id"])
        if g.nodes[cid].kind in ("class", "endpoint", "table", "event"):
            add(cid, "retrieval", "considered")

    comp_of = {}
    for c in impact.get("components", []):
        st = "modified" if c["is_seed"] else "impacted"
        add(c["id"], "impact", st, level=c["level"], score=c["score"], explanation=c["explanation"])
        for m in c["members"]:
            comp_of[m] = c["id"]
        if c["is_seed"]:
            link(tid, c["id"], "AFFECTS", "scope")
    for s in scope.get("seeds", []):
        cid = component_of(g, s["node_id"])
        if cid in nodes:
            nodes[cid]["status"] = "modified"
            nodes[cid]["change"] = s["change"]
            nodes[cid]["stage"] = "scope"
            nodes[cid].setdefault("seed_reasons", []).append(s["reason"])
            link(tid, cid, "AFFECTS", "scope")
    # impact paths, aggregated to component level
    for i in impact.get("impacted", []):
        for e in i["path"]:
            a, b = comp_of.get(e["src"], component_of(g, e["src"])), comp_of.get(e["dst"], component_of(g, e["dst"]))
            if a in nodes and b in nodes:
                link(a, b, e["kind"], "impact", derivation=e["derivation"], on_path=True)
    # module containers
    for s in impact.get("services", []):
        add(s["id"], "impact", "impacted" if s["cross_service"] else "modified", level=s["level"], kind="module")
    for n in list(nodes.values()):
        if n["kind"] != "module" and n.get("module") and f"module:{n['module']}" in nodes:
            n["parent"] = f"module:{n['module']}"
    # tests
    tests = impact.get("tests", {})
    for t in tests.get("update", []) + tests.get("rerun", [])[:25]:
        tc = t.get("test_class")
        if not tc:
            continue
        add(tc, "test_plan", "test", test_action="update" if t in tests.get("update", []) else "rerun",
            parent=f"module:{g.nodes[tc].module}" if f"module:{g.nodes[tc].module}" in nodes else None)
        target = comp_of.get(t["covers"], component_of(g, t["covers"]))
        link(tc, target, "TESTS", "test_plan")
    for m in tests.get("missing", []):
        cid = comp_of.get(m["id"], component_of(g, m["id"]))
        if cid in nodes:
            nodes[cid]["untested"] = nodes[cid].get("untested", 0) + 1
            nodes[cid].setdefault("untested_methods", []).append(m["name"])
    # planned additions (the "after" state)
    for a in scope.get("additions", []):
        aid = f"new:{a['id']}"
        parent = a["parent_node_id"] if a["parent_node_id"] in g.nodes else f"new:{a['parent_node_id']}"
        pc = component_of(g, parent) if parent in g.nodes else parent
        module = g.nodes[pc].module if pc in g.nodes else None
        add(aid, "plan", "new", label=a["name"], kind=f"new-{a['kind']}", module=module,
            explanation=a["reason"], signature=a.get("signature"),
            parent=f"module:{module}" if module and f"module:{module}" in nodes else None)
        if pc in nodes:
            link(pc, aid, "CONTAINS" if a["kind"] != "endpoint" else "EXPOSES", "plan", planned=True)
        for u in a["uses_node_ids"]:
            uc = comp_of.get(u, component_of(g, u)) if u in g.nodes else f"new:{u}"
            if uc not in nodes and u in g.nodes:
                add(uc, "plan", "context")
                if g.nodes[uc].module and f"module:{g.nodes[uc].module}" not in nodes:
                    add(f"module:{g.nodes[uc].module}", "plan", "context", kind="module")
                if g.nodes[uc].module:
                    nodes[uc]["parent"] = f"module:{g.nodes[uc].module}"
            violates = any(v["addition"] == a["id"] and v["target"] == u for v in impact.get("boundary_violations", []))
            kind = "VIOLATES" if violates else ("HTTP_CALLS" if u in g.nodes and g.nodes[u].kind == "endpoint"
                                                and g.nodes[u].module != module else "USES")
            link(aid, uc, kind, "plan", planned=True)
    # Phase 2: what the implementation really changed (recorded from the branch graph)
    actual = (run.get("implementation") or {}).get("actual") or {}
    for cid in actual.get("classes_modified", []):
        if cid in g.nodes:
            rec = add(cid, "implementation", "modified")
            rec["implemented"] = True
    for n in actual.get("nodes", []):
        stage = "testing" if n["kind"] in ("test", "test_method") else "implementation"
        if n["kind"] == "test_method":
            continue
        rec = add(n["id"], stage, "new", label=n["name"], kind=n["kind"], module=n["module"],
                  parent=f"module:{n['module']}" if f"module:{n['module']}" in nodes else None)
        rec["implemented"] = True
        owner = next((c for c in actual.get("classes_modified", []) if c in nodes and g.nodes[c].file == n.get("file")), None)
        if owner:
            link(owner, n["id"], "CONTAINS" if n["kind"] != "endpoint" else "EXPOSES", stage)
    # cap untested lists
    for n in nodes.values():
        if "untested_methods" in n:
            n["untested_methods"] = n["untested_methods"][:12]
    return {"nodes": list(nodes.values()), "edges": list(edges.values())}
