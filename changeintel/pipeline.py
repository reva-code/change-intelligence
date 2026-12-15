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
STAGES = ["ticket", "requirements", "retrieval", "scope", "impact", "plan", "test_plan", "risk", "approval"]
PHASE2_STAGES = ["branch", "baseline", "implementation", "testing", "repair", "graph_update", "pull_request",
                 "ticket_update"]


class Pipeline:
    """Phase 1: the analysis is done by the Change Engineer agent (Claude Agent SDK) with its subagents, skills and
    the engine's tools; this class fetches the ticket, runs that session, and enforces the approval gate."""

    def __init__(self, store: Store, runner, boards, repo_root: Path, repo_slug: str, blob_url=None):
        self.store, self.runner, self.boards = store, runner, boards
        self.repo_root, self.repo_slug = repo_root, repo_slug
        self.blob_url = blob_url or (lambda path, line=None: None)
        self._threads: dict[str, threading.Thread] = {}
        self.ci_status_fn = None   # sha -> CI status dict (set by the API context; tests leave it off)

    def start(self, ticket_id: int, background: bool = True, fresh: bool = False, budget_usd: float | None = None) -> dict:
        snap = self.store.latest_snapshot(self.repo_slug)
        run = {"id": uuid.uuid4().hex[:10], "ticket_id": str(ticket_id), "title": None, "state": "running",
               "stage": "ticket", "created_at": time.time(), "engine": "agent",
               "snapshot": {"id": snap["id"], "commit": snap["commit_sha"]} if snap else None,
               "stages": {s: {"status": "pending"} for s in STAGES + PHASE2_STAGES},
               "gates": [{"gate": "analysis", "status": "pending"}, {"gate": "implementation", "status": "locked"}]}
        for s in PHASE2_STAGES:
            run["stages"][s]["status"] = "phase2"
        if budget_usd is not None:
            run["budget_usd"] = round(float(budget_usd), 2)   # this run's LiteLLM limit (analysis and Phase 2)
        from .agentic.agents import agent_config
        run["agent_config"] = agent_config()     # models + fingerprint of agents/ and skills/, to compare setups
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
        else:
            self._close_gateway_key(run)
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
    def _close_gateway_key(self, run: dict) -> None:
        """The run is over: block its LiteLLM key (it stays in the UI with its spend)."""
        from . import llm_gateway
        gw = llm_gateway.get(Path(self.store.path).parent)
        if gw is not None and run.get("llm_gateway"):
            try:
                gw.close(run)
            except llm_gateway.GatewayError as e:
                self._event(run, run.get("stage") or "approval", "warning", f"Could not block the LiteLLM key: {e}")

    def _event(self, run, stage, type_, message, data=None):
        return self.store.add_event(run["id"], stage, type_, message, data)

    def _stage(self, run, name):
        run["stage"] = name
        run["stages"][name].update({"status": "running", "started": time.time()})
        self.store.save_run(run)

    def _done(self, run, name, **meta):
        run["stages"][name].update({"status": "done", "finished": time.time(), **meta})
        self.store.save_run(run)

    def _event(self, run, stage, type_, message, data=None):
        return self.store.add_event(run["id"], stage, type_, message, data)

    def _run(self, run: dict) -> None:
        try:
            self._analyze(run)
        except Exception as e:
            stage = run.get("stage")
            run["stages"].setdefault(stage, {}).update({"status": "failed", "error": str(e)})
            run["state"] = "failed"
            run["error"] = {"stage": stage, "message": str(e), "trace": traceback.format_exc()[-2000:]}
            self._event(run, stage, "error", f"{stage} failed: {e}")
            self.store.save_run(run)

    def _analyze(self, run: dict, resume_prompt: str | None = None) -> None:
        from .agentic.agents import analysis_spec
        from .agentic.analysis_tools import AnalysisContext, analysis_server
        from .agentic.hooks import make_hooks
        if resume_prompt is None:
            run["stages"]["ticket"].update({"status": "running", "started": time.time()})
            ticket = self.boards.get(int(run["ticket_id"]))
            run["ticket"], run["title"] = ticket, ticket["title"]
            self._event(run, "ticket", "ticket", f"Work item #{ticket['id']} received: {ticket['title']}",
                        {"state": ticket.get("state"), "priority": ticket.get("priority"), "url": ticket.get("url")})
            from .agentic import artifacts as A
            art = A.save(run, "ticket", Path(self.store.path).parent, "received")
            run["stages"]["ticket"].update({"status": "done", "finished": time.time()})
            self._event(run, "ticket", "ticket", f"Saved {Path(art['file']).name}", {"file": art["file"]})
            self.store.save_run(run)

        ctx = AnalysisContext(self.store, run, self.repo_root, self.ci_status_fn)
        server, tools = analysis_server(ctx)
        hooks, pre = make_hooks("analysis", emit=lambda st, ty, msg, data: ctx.event(st, ty, msg, data),
                                stage_for=lambda: run.get("stage") or "retrieval")
        session = run.get("agent_session") or {}
        spec = analysis_spec(run, server, tools, hooks, pre, resume=session.get("session_id") if resume_prompt else None,
                             prompt=resume_prompt)
        spec.finished = lambda: bool(run.get("analysis_finished") or run.get("pause_for_answers"))
        from . import llm_gateway
        gw = llm_gateway.get(Path(self.store.path).parent)
        if gw is not None:          # LiteLLM decides the models and enforces the run's budget
            spec.env = gw.session_env(run, spec.model)
            spec.max_budget_usd = None
            b = gw.budget(run) or {}
            budget = (f"LiteLLM key {run['llm_gateway']['key_alias']}, budget "
                      + (f"${b['max_budget']:.2f}" if b.get("max_budget") is not None else "unlimited"))
        else:
            spent = float(session.get("cost_usd") or 0)
            spec.max_budget_usd = max(0.05, spec.max_budget_usd - spent)
            budget = f"budget ${spec.max_budget_usd:.2f}"
        self.store.save_run(run)
        if resume_prompt is None:
            self._event(run, "requirements", "agent", "BMAD team started: orchestrator (" + spec.model + "), "
                        + ", ".join(f"{k} ({v.model})" for k, v in spec.agents.items()) + f"; {budget}")
        started = time.time()
        res = self.runner.run(spec)
        from .tracing import phase_cost, record_session
        _, added = record_session(run, res, "analysis", "orchestrator", spec.model, started, resumed=bool(spec.resume))
        total = phase_cost(run, "analysis")
        run["agent_session"] = {"session_id": res.session_id or session.get("session_id"), "subtype": res.subtype,
                                "turns": res.turns + int(session.get("turns") or 0),
                                "cost_usd": round(total, 4), "summary": res.text[:2000], "denials": res.denials}
        run["llm_cost_usd"] = run["agent_session"]["cost_usd"]
        self._event(run, run.get("stage") or "risk", "llm", f"Agent session ended: {res.subtype}, {res.turns} turns, "
                    f"${added:.2f}", {"meta": {"model": spec.model, "cost_usd": added, "turns": res.turns,
                                               "session_id": res.session_id}})
        from .agentic.runner import usage_limited
        over = llm_gateway.budget_exceeded(res.text) if gw is not None else None
        limit = usage_limited(res.text)
        if over and not run.get("analysis_finished"):
            alias = run["llm_gateway"]["key_alias"]
            run["state"] = "paused_limit"
            run["limit_message"] = f"LiteLLM budget for this run is used up. Raise it in LiteLLM → Virtual Keys → {alias}, then Resume."
            run["limit_kind"] = "budget"
            self._event(run, run.get("stage") or "requirements", "gate", "Paused: " + run["limit_message"]
                        + " Everything recorded so far is kept.", {"limit": over, "key_alias": alias})
            self.store.save_run(run)
            return
        if limit and not run.get("analysis_finished"):
            run["state"] = "paused_limit"
            run["limit_message"] = limit
            run["limit_kind"] = "usage"
            self._event(run, run.get("stage") or "requirements", "gate", f"Paused: Claude usage limit reached ({limit}). "
                        "Everything recorded so far is kept; resume when the limit resets.", {"limit": limit})
            self.store.save_run(run)
            return
        if run.get("pause_for_answers") and not run.get("analysis_finished"):
            run["state"] = "awaiting_answers"
            run["stage"] = "requirements"
            self._event(run, "requirements", "gate", "Waiting for the requester to answer the validation questions in Backstage",
                        {"questions": run["pause_for_answers"]})
            self.store.save_run(run)
            return
        if not run.get("analysis_finished"):
            missing = [k for k in ("requirements", "scope", "plan", "test_plan", "risk") if not run.get(k)]
            why = "usage budget reached" if "budget" in res.subtype else res.subtype
            raise RuntimeError(f"the agent stopped before finishing the analysis ({why}); missing: {', '.join(missing)}")
        run["stage"] = "approval"
        run["stages"]["approval"].update({"status": "running", "started": time.time()})
        run["state"] = "awaiting_approval"
        self._event(run, "approval", "gate", "Waiting for human approval of the analysis and plan")
        self.store.save_run(run)

    def answer(self, run_id: str, answers: dict[str, str], actor: str | None, background: bool = True) -> dict:
        """The requester answers the Validation agent's questions; the same agent session resumes."""
        from .agentic import artifacts as A
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        if run["state"] != "awaiting_answers":
            raise ValueError(f"run is {run['state']}; nothing is waiting for answers")
        known = {q["id"] for q in (run.get("validation") or {}).get("questions", [])}
        answers = {k: v.strip() for k, v in answers.items() if k in known and v and v.strip()}
        missing = [q for q in run.get("pause_for_answers", []) if q not in answers]
        if missing:
            raise ValueError("answers are required for: " + ", ".join(missing))
        cl = run.setdefault("clarifications", {})
        qtext = {q["id"]: q["question"] for q in (run.get("validation") or {}).get("questions", [])}
        for k, v in answers.items():
            cl[k] = {"question": qtext.get(k, ""), "answer": v[:1000], "by": actor, "at": time.time()}
        run.pop("pause_for_answers", None)
        run["state"] = "running"
        A.save(run, "validation", Path(self.store.path).parent)
        self._event(run, "requirements", "answer", f"{actor or 'requester'} answered {len(answers)} question(s)",
                    {"answers": answers})
        self.store.save_run(run)
        prompt = ("The requester answered the validation questions:\n" + "\n".join(
            f"- {k}: {v}" for k, v in answers.items()) + "\nContinue the bmad-workflow: delegate to the validator to "
            "record the validation again with these answers, then continue with the analyst and the rest of the relay.")
        if background:
            t = threading.Thread(target=self._resume, args=(run, prompt), daemon=True)
            self._threads[run_id] = t
            t.start()
        else:
            self._resume(run, prompt)
        return self.store.get_run(run_id)

    def resume(self, run_id: str, actor: str | None, background: bool = True) -> dict:
        """Continue a run that paused at the Claude usage limit, in the same agent session."""
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        if run["state"] != "paused_limit":
            raise ValueError(f"run is {run['state']}; only runs paused at the usage limit can be resumed")
        run["state"] = "running"
        run.pop("limit_message", None)
        kind = run.pop("limit_kind", "usage")
        done = [k for k in ("validation", "requirements", "scope", "plan", "test_plan") if run.get(k)]
        reviewed = [n for n, a in (run.get("artifacts") or {}).items() if a.get("reviews")]
        self._event(run, run.get("stage") or "requirements", "phase2", f"Resumed by {actor or 'unknown'} after the "
                    + ("LiteLLM budget was raised" if kind == "budget" else "usage limit"))
        self.store.save_run(run)
        prompt = ("You were interrupted by a usage limit. Already recorded: " + (", ".join(done) or "nothing")
                  + "; documents already reviewed: " + (", ".join(reviewed) or "none")
                  + ". Continue the bmad-workflow from the first step that is not done (use read_artifact to check), "
                    "without redoing finished steps, until finish_analysis succeeds.")
        if background:
            t = threading.Thread(target=self._resume, args=(run, prompt), daemon=True)
            self._threads[run_id] = t
            t.start()
        else:
            self._resume(run, prompt)
        return self.store.get_run(run_id)

    def _resume(self, run: dict, prompt: str) -> None:
        try:
            self._analyze(run, resume_prompt=prompt)
        except Exception as e:
            stage = run.get("stage")
            run["stages"].setdefault(stage, {}).update({"status": "failed", "error": str(e)})
            run["state"] = "failed"
            run["error"] = {"stage": stage, "message": str(e), "trace": traceback.format_exc()[-2000:]}
            self._event(run, stage, "error", f"{stage} failed: {e}")
            self.store.save_run(run)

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
