"""Phase 2 orchestration: controlled implementation of an approved plan.

State machine on run["state"]:
  awaiting_approval -> approved -> implementing -> testing -> (repairing) -> pr_created
  stop states: needs_review (a human must decide), failed (infrastructure/system error)

Nothing here touches code unless the analysis gate is approved (workspace.require_approved).
Every step writes timeline events into the same event log Phase 1 uses, so Backstage's timeline and
graph Replay show what really happened.
"""
from __future__ import annotations

import threading
import time
import traceback
from pathlib import Path
from typing import Callable

import json
import os
import subprocess
import sys

from . import workspace as ws_mod
from .facts import module_facts
from .scope import ScopeGuard, choose_slice
from .store import Store
from .testrunner import classify, run_module_tests, summarize

AGENT_BUDGET_USD = float(os.environ.get("CI_AGENT_BUDGET_USD", "1.0"))
REPAIR_BUDGET_USD = float(os.environ.get("CI_REPAIR_BUDGET_USD", "0.3"))
IMPL_BUDGET_USD = float(os.environ.get("CI_IMPL_BUDGET_USD", "1.6"))     # whole Phase 2 run
MAX_REPAIRS = int(os.environ.get("CI_MAX_REPAIRS", "2"))
AUTO_PR = os.environ.get("CI_AUTO_PR", "false").lower() == "true"
AGENT_MODEL = os.environ.get("CI_AGENT_MODEL", "sonnet")
AGENT_TOOLS = ["read_file", "search_code", "search_graph", "apply_patch", "compile", "run_tests", "git_diff"]

AGENT_SYSTEM = """You implement an APPROVED change plan in a Java 17 / Spring Boot repository, using only the
tools provided (no shell). Rules:
- Implement only the approved steps listed below, in order. Do not refactor or touch anything else.
- Read a file before editing it. Edit with apply_patch: old_text must match exactly once.
- If the scope guard BLOCKS a change, do not retry it; work within the plan or report it.
- Follow the repository's existing patterns (exception handler, error DTO, Lombok, mapper, test style).
- Tests: add the approved test cases to the EXISTING test classes named in the cases; create a new test class
  only when the case says so.
- Pre-existing test failures listed below are not yours: do not fix or modify those tests.
- Workflow: implement → compile → fix compile errors → run_tests on the test classes you touched → stop.
- Be economical: read only what you need, keep edits minimal. When done, return the JSON summary."""

REPAIR_SYSTEM = AGENT_SYSTEM + """
You are now in a REPAIR or FOLLOW-UP pass on your earlier change. Either the change causes the failures listed
below (compile errors, or tests that passed before, or new tests), or a reviewer asks you to finish remaining
approved steps and address scope flags (reviewer_instructions). Diagnose first, then make the smallest fix. Never weaken or delete a test to
make it pass, never touch pre-existing failures. If you cannot fix it safely within the approved scope, say so
in steps_not_done/notes and stop."""

AGENT_SCHEMA = {"type": "object", "additionalProperties": False,
                "required": ["summary", "steps_done", "steps_not_done", "tests_added", "notes"],
                "properties": {"summary": {"type": "string", "maxLength": 800},
                               "steps_done": {"type": "array", "items": {"type": "integer"}},
                               "steps_not_done": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                                             "required": ["n", "why"],
                                                                             "properties": {"n": {"type": "integer"},
                                                                                            "why": {"type": "string", "maxLength": 300}}}},
                               "tests_added": {"type": "array", "items": {"type": "string"}, "maxItems": 30},
                               "notes": {"type": "array", "items": {"type": "string", "maxLength": 300}, "maxItems": 8}}}

TestRunner = Callable[[Path, str, list[str] | None], dict]
# agent(run, workspace, prompt) -> {"result": dict, "meta": dict}
Agent = Callable[[dict, "ws_mod.Workspace", str], dict]

ACTIVE_STATES = {"implementing", "testing", "repairing", "publishing"}


def _default_runner(root: Path, module: str, tests: list[str] | None = None) -> dict:
    return run_module_tests(root, module, tests, java_home=os.environ.get("CI_JAVA_HOME"))


def _accepts_repair(fn) -> bool:
    import inspect
    try:
        return "repair" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


class Implementation:
    def __init__(self, store: Store, base_repo: Path, worktrees: Path, runner: TestRunner | None = None,
                 agent: Agent | str = "claude", data_dir: Path | None = None, indexer=None, publisher=None,
                 boards=None, repo_url: str | None = None):
        """agent: a callable, or the string "claude" to use the real CLI agent (explicit: it costs usage)."""
        self.store, self.base_repo, self.worktrees = store, base_repo, worktrees
        self.runner = runner or _default_runner
        self.data_dir = data_dir or worktrees.parent
        self.compiler = None   # tests inject a fake compiler; default is the offline Maven test-compile
        self.indexer = indexer
        self.ci_status_fn = None
        self.publisher, self.boards, self.repo_url = publisher, boards, repo_url
        if agent == "claude":
            self.agent = self._claude_agent
        elif callable(agent):
            self.agent = agent
        else:
            raise ValueError("agent must be a callable or 'claude'")
        self._threads: dict[str, threading.Thread] = {}

    # ── public ─────────────────────────────────────────────────
    def start(self, run_id: str, actor: str | None, background: bool = True) -> dict:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        ws_mod.require_approved(run)
        if run["state"] in ACTIVE_STATES:
            raise ValueError("implementation is already running")
        if run["state"] not in ("approved", "needs_review"):
            raise ValueError(f"run is {run['state']}; implementation starts from an approved analysis")
        if run["state"] == "needs_review" and run.get("implementation", {}).get("pr"):
            raise ValueError("a pull request already exists for this run")
        gate = next(g for g in run["gates"] if g["gate"] == "implementation")
        gate.update({"status": "started", "decided_by": actor, "decided_at": time.time()})
        run["state"] = "implementing"
        prev = run.get("implementation") or {}
        run["implementation"] = {"started_by": actor, "started_at": time.time(),
                                 "attempt_history": prev.get("attempt_history", []) + ([{k: prev.get(k) for k in
                                     ("started_by", "started_at", "stopped_at", "cost_usd")}] if prev else []),
                                 "cost_usd": prev.get("cost_usd", 0)}
        self.store.save_run(run)
        self.store.add_event(run_id, "branch", "phase2", f"Implementation started by {actor or 'unknown'}", {"actor": actor})
        if background:
            t = threading.Thread(target=self._run, args=(run_id,), daemon=True)
            self._threads[run_id] = t
            t.start()
        else:
            self._run(run_id)
        return self.store.get_run(run_id)

    # ── steps ──────────────────────────────────────────────────
    def _run(self, run_id: str) -> None:
        run = self.store.get_run(run_id)
        try:
            ws = self.step_branch(run)
            self.step_baseline(run, ws)
            self.step_implementation(run, ws)
            verdict = self.step_testing(run, ws)
            attempt = 0
            while not verdict["ok"] and attempt < MAX_REPAIRS:
                attempt += 1
                if not self.step_repair(run, ws, verdict, attempt):
                    break
                verdict = self.step_testing(run, ws, label=f"after repair {attempt}")
            run["implementation"]["verdict"] = verdict
            if not verdict["ok"]:
                run["state"] = "needs_review"
                run["implementation"]["stopped_at"] = "testing"
                self._event(run, "repair", "gate", f"Stopped for human review: {verdict['reason']}", {"verdict": verdict})
                self.store.save_run(run)
                return
            self.step_graph_update(run, ws)
            blocked = [f for f in run["implementation"]["scope_audit"]["findings"] if f["decision"] == "block"]
            if blocked:
                run["state"] = "needs_review"
                run["implementation"]["stopped_at"] = "scope"
                self._event(run, "graph_update", "gate", f"Stopped for human review: {len(blocked)} change(s) outside the "
                            "allowed scope are in the diff", {"findings": blocked})
                self.store.save_run(run)
                return
            run["state"] = "ready_for_pr"
            run["implementation"]["stopped_at"] = "verified"
            self._event(run, "graph_update", "gate", "Verified: no new test failures, scope checks passed. "
                        + ("Opening the pull request." if AUTO_PR else "Waiting for a human to create the pull request."))
            self.store.save_run(run)
            if AUTO_PR:
                self._publish(run, ws, actor="automation")
        except ws_mod.NotApproved as e:
            self._fail(run, "branch", str(e), state="needs_review")
        except Exception as e:  # report every failure with its stage; never leave a run 'implementing'
            self._fail(run, run.get("stage") or "branch", f"{type(e).__name__}: {e}", trace=traceback.format_exc())

    def step_branch(self, run: dict) -> ws_mod.Workspace:
        self._stage(run, "branch")
        ws = ws_mod.create(self.base_repo, self.worktrees, run)
        run["implementation"].update({"branch": ws.branch, "worktree": str(ws.path), "base_commit": ws.base_commit})
        self._event(run, "branch", "git", f"Branch {ws.branch} created from {ws.base_commit[:8]} in an isolated worktree",
                    {"branch": ws.branch, "base_commit": ws.base_commit})
        self._done(run, "branch")
        return ws

    def baseline_modules(self, run: dict) -> list[str]:
        """Modules whose tests form the baseline: every module the plan edits plus every affected service."""
        mods = []
        for st in (run.get("plan") or {}).get("steps", []):
            for f in st["files"] + st["new_files"]:
                mods.append(f.split("/", 1)[0])
        mods += [s["module"] for s in (run.get("impact") or {}).get("services", [])]
        g = self.store.load_graph()
        return [m for m in dict.fromkeys(mods) if g.nodes.get(f"module:{m}") is not None
                and g.nodes[f"module:{m}"].attrs.get("status") == "built"]

    def step_baseline(self, run: dict, ws: ws_mod.Workspace) -> dict:
        self._stage(run, "baseline")
        modules = self.baseline_modules(run)
        from .ci_status import ci_java_version, local_jdk
        want = ci_java_version(self.store.load_graph())
        home = local_jdk(want)
        if home:
            os.environ["CI_JAVA_HOME"] = home
            run["implementation"]["jdk"] = {"ci": want, "local": home, "match": True}
            self._event(run, "baseline", "tests", f"Using JDK {want}, the same version the repository's CI builds with")
        elif want:
            os.environ.pop("CI_JAVA_HOME", None)
            run["implementation"]["jdk"] = {"ci": want, "local": None, "match": False}
            self._event(run, "baseline", "warning", f"CI builds with JDK {want}, which is not installed here; tests run on "
                        "the default JDK, so CI results can differ from these", {"ci_jdk": want})
        base_ci = run.get("base_ci") or (self.ci_status_fn(ws.base_commit) if self.ci_status_fn else None)
        if base_ci:
            run["implementation"]["base_ci"] = base_ci
            if base_ci.get("state") == "failure":
                self._event(run, "baseline", "warning", "CI was already failing before this change: "
                            f"{(base_ci.get('errors') or ['see CI'])[0][:200]}", base_ci)
        self._event(run, "baseline", "tests", f"Capturing the test baseline before any change: {', '.join(modules)}",
                    {"modules": modules})
        baseline = {}
        for m in modules:
            res = self.runner(ws.path, m, None)
            s = {**summarize(res["results"]), "exit_code": res["summary"].get("exit_code"),
                 "duration_s": res["summary"].get("duration_s"), "build_error": res["summary"].get("build_error")}
            baseline[m] = {"summary": s, "results": res["results"]}
            if s.get("build_error"):
                msg = f"{m}: the build fails before any change"
            elif s["total"] == 0:
                msg = f"{m}: compiles; has no tests"
            else:
                bad = s["failed"] + s["errors"]
                msg = f"{m}: {s['passed']}/{s['total']} passing" + (f", {bad} already failing" if bad else "") \
                      + (f" ({s['environment']} environment)" if s["environment"] else "")
            self._event(run, "baseline", "tests", msg, {"module": m, "summary": s})
        # the build itself rewrites some tracked files (OpenAPI @Generated timestamps): record and undo that drift
        drift = ws.changed_files(include_untracked=False)
        ws.restore(drift)
        run["implementation"]["baseline"] = {"commit": ws.base_commit, "modules": baseline, "captured_at": time.time(),
                                             "build_drift": drift}
        if drift:
            self._event(run, "baseline", "git", f"{len(drift)} file(s) are rewritten by the build itself "
                        "(generated code); restored and excluded from scope checks", {"files": drift[:50]})
        totals = {k: sum(b["summary"][k] for b in baseline.values()) for k in ("total", "passed", "failed", "errors", "skipped")}
        self._event(run, "baseline", "tests", f"Baseline captured: {totals['passed']}/{totals['total']} passing, "
                    f"{totals['failed'] + totals['errors']} pre-existing failure(s) fingerprinted", {"totals": totals})
        self._done(run, "baseline", totals=totals)
        return baseline

    def step_implementation(self, run: dict, ws: ws_mod.Workspace) -> dict:
        self._stage(run, "implementation")
        sl = choose_slice(run)
        run["implementation"]["slice"] = sl
        self.store.save_run(run)
        steps = [s for s in run["plan"]["steps"] if s["n"] in sl["steps"]]
        self._event(run, "implementation", "scope", f"Implementing {len(steps)} of {len(run['plan']['steps'])} plan steps "
                    f"in {sl['module']}; {len(sl['deferred_steps'])} step(s) in other services deferred to follow-ups",
                    {"slice": sl, "lit": [n for s in steps for n in s["node_ids"] if not n.startswith("new:")][:30]})
        prompt = self.agent_prompt(run, sl, steps)
        out = self.agent(run, ws, prompt)
        res, meta = out["result"], out["meta"]
        if meta.get("subtype") == "error_max_budget_usd" or (not res.get("steps_done") and "max_budget" in " ".join(res.get("notes", []))):
            res = self.progress_from_diff(run, ws, steps, res)
            self._event(run, "implementation", "warning", "The agent reached its usage cap before summarising; "
                        "progress below is derived from the diff")
        run["implementation"]["agent"] = {"result": res, "meta": meta}
        run["implementation"]["cost_usd"] = round(run["implementation"].get("cost_usd", 0) + (meta.get("cost_usd") or 0), 4)
        # deterministic audit of the final diff: the agent could only write via apply_patch, but verify anyway
        audit = self.audit_diff(run, ws)
        run["implementation"]["scope_audit"] = audit
        self._event(run, "implementation", "llm", f"Agent finished: steps done {res.get('steps_done')}, "
                    f"{len(res.get('tests_added', []))} test(s) added, {len(audit['files'])} file(s) changed "
                    f"(${meta.get('cost_usd') or 0:.2f}, {meta.get('num_turns', '?')} turns)", {"meta": meta,
                    "lit": audit["lit"]})
        for f in audit["findings"]:
            self._event(run, "implementation", "warning" if f["decision"] != "block" else "error",
                        f"Scope {f['decision']}: {f['path']}: {'; '.join(f['reasons'])}", f)
        self._done(run, "implementation", files=len(audit["files"]), flagged=sum(f["decision"] == "flag" for f in audit["findings"]),
                   blocked=sum(f["decision"] == "block" for f in audit["findings"]))
        return res

    # ── human-directed follow-up after review ──────────────────
    def continue_work(self, run_id: str, actor: str | None, instructions: str, background: bool = True) -> dict:
        """A reviewer asks the agent to finish or correct something (within the approved scope and the remaining
        Phase 2 budget). The result goes through the same tests, scope audit and planned-vs-actual again."""
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        ws_mod.require_approved(run)
        im = run.get("implementation") or {}
        if run["state"] not in ("needs_review", "ready_for_pr") or im.get("pr"):
            raise ValueError(f"run is {run['state']}; follow-up work needs a reviewed implementation without a PR")
        spent = im.get("cost_usd", 0)
        if spent + REPAIR_BUDGET_USD > IMPL_BUDGET_USD + 1e-9:
            raise ValueError(f"the Phase 2 budget (${IMPL_BUDGET_USD:.2f}) is used up (spent ${spent:.2f})")
        instructions = (instructions or "").strip()[:2000]
        if not instructions:
            raise ValueError("instructions are required")
        run["state"] = "implementing"
        im.setdefault("followups", []).append({"by": actor, "at": time.time(), "instructions": instructions})
        self.store.save_run(run)
        self._event(run, "implementation", "phase2", f"Follow-up requested by {actor or 'unknown'}: {instructions[:200]}",
                    {"actor": actor})
        if background:
            t = threading.Thread(target=self._continue, args=(run_id, instructions), daemon=True)
            self._threads[run_id] = t
            t.start()
        else:
            self._continue(run_id, instructions)
        return self.store.get_run(run_id)

    def _continue(self, run_id: str, instructions: str) -> None:
        run = self.store.get_run(run_id)
        im = run["implementation"]
        ws = ws_mod.Workspace(Path(im["worktree"]), im["branch"], im["base_commit"])
        try:
            steps = [s for s in run["plan"]["steps"] if s["n"] in im["slice"]["steps"]]
            remaining = [s for s in steps if s["n"] not in im.get("agent", {}).get("result", {}).get("steps_done", [])]
            flags = [f for f in im.get("scope_audit", {}).get("findings", []) if f["decision"] != "allow"]
            verdict = {"ok": False, "reason": "reviewer follow-up", "failures": [], "compile_errors": [],
                       "reviewer_instructions": instructions,
                       "remaining_steps": [{k: s[k] for k in ("n", "title", "description", "files", "new_files")} for s in remaining],
                       "scope_flags": flags}
            self.step_repair(run, ws, verdict, attempt=len(im.get("repairs", [])) + 1, label="Follow-up")
            v = self.step_testing(run, ws, label="after follow-up")
            run["implementation"]["verdict"] = v
            res = run["implementation"]["repairs"][-1]["result"]
            done = set(im.get("agent", {}).get("result", {}).get("steps_done", [])) | set(res.get("steps_done", []))
            im["agent"]["result"]["steps_done"] = sorted(done)
            im["agent"]["result"]["steps_not_done"] = [x for x in im["agent"]["result"].get("steps_not_done", [])
                                                       if x["n"] not in done]
            n_steps = len(im["slice"]["steps"])
            im["agent"]["result"]["summary"] = (f"{len(done)} of {n_steps} approved steps done after "
                                                f"{len(im.get('followups', []))} reviewer follow-up(s). Latest pass: "
                                                f"{res.get('summary', '')[:400]}")
            self._finish_after_tests(run, ws, v)
        except Exception as e:
            self._fail(run, run.get("stage") or "implementation", f"{type(e).__name__}: {e}", state="needs_review",
                       trace=traceback.format_exc())

    def recheck(self, run_id: str, actor: str | None) -> dict:
        """Re-run compile, tests vs the baseline, scope audit and planned-vs-actual on the branch. No AI."""
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        ws_mod.require_approved(run)
        im = run.get("implementation") or {}
        if run["state"] not in ("needs_review", "ready_for_pr") or im.get("pr") or not im.get("worktree"):
            raise ValueError(f"run is {run['state']}; checks can be re-run on an implemented branch without a PR")
        ws = ws_mod.Workspace(Path(im["worktree"]), im["branch"], im["base_commit"])
        run["state"] = "testing"
        self._event(run, "testing", "phase2", f"Checks re-run by {actor or 'unknown'} (no AI)")
        self.store.save_run(run)
        try:
            v = self.step_testing(run, ws, label="re-check")
            run["implementation"]["verdict"] = v
            run["implementation"]["scope_audit"] = self.audit_diff(run, ws)
            self._finish_after_tests(run, ws, v)
        except Exception as e:
            self._fail(run, "testing", f"{type(e).__name__}: {e}", state="needs_review", trace=traceback.format_exc())
        return self.store.get_run(run_id)

    def _finish_after_tests(self, run: dict, ws: ws_mod.Workspace, verdict: dict) -> None:
        if not verdict["ok"]:
            run["state"] = "needs_review"
            run["implementation"]["stopped_at"] = "testing"
            self._event(run, "testing", "gate", f"Stopped for human review: {verdict['reason']}", {"verdict": verdict})
            self.store.save_run(run)
            return
        self.step_graph_update(run, ws)
        blocked = [f for f in run["implementation"]["scope_audit"]["findings"] if f["decision"] == "block"]
        run["state"] = "needs_review" if blocked else "ready_for_pr"
        run["implementation"]["stopped_at"] = "scope" if blocked else "verified"
        self._event(run, "graph_update", "gate", "Stopped for human review: blocked changes in the diff" if blocked else
                    "Verified: no new test failures, scope checks passed. Waiting for a human to create the pull request.")
        self.store.save_run(run)

    # ── steps 6-7: pull request + work item ────────────────────
    def create_pr(self, run_id: str, actor: str | None) -> dict:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        ws_mod.require_approved(run)
        im = run.get("implementation") or {}
        verified = run["state"] == "ready_for_pr" or (run["state"] == "needs_review" and im.get("stopped_at") == "verified"
                                                      and im.get("verdict", {}).get("ok"))
        if verified and im.get("commit") and run["stages"].get("pull_request", {}).get("status") == "failed":
            self._event(run, "pull_request", "phase2", f"Retrying publication, requested by {actor or 'unknown'}")
        if not verified:
            raise ValueError(f"run is {run['state']}; a pull request needs a verified implementation with no new failures")
        if im.get("pr"):
            raise ValueError(f"pull request already exists: {im['pr']['url']}")
        if any(f["decision"] == "block" for f in im.get("scope_audit", {}).get("findings", [])):
            raise ValueError("the diff contains blocked changes")
        ws = ws_mod.Workspace(Path(im["worktree"]), im["branch"], im["base_commit"])
        self._publish(run, ws, actor)
        return self.store.get_run(run_id)

    def _publish(self, run: dict, ws: ws_mod.Workspace, actor: str | None) -> None:
        from .publish import commit_message, pr_body, ticket_update_html
        if self.publisher is None:
            raise RuntimeError("no publisher configured")
        im = run["implementation"]
        run["state"] = "publishing"
        self._stage(run, "pull_request")
        try:
            ws.restore(im["baseline"]["build_drift"])
            pending = [f for f in subprocess.run(["git", "-C", str(ws.path), "status", "--porcelain"], capture_output=True,
                                                 text=True).stdout.splitlines() if f.strip()]
            if im.get("commit") and ws.head() == im["commit"] and not pending:
                self._event(run, "pull_request", "git", f"Resuming publication: commit {im['commit'][:8]} already exists")
            else:
                files = [f for f in ws.changed_files() if f not in set(im["baseline"]["build_drift"])]
                sha = self.publisher.commit(ws, files, commit_message(run))
                im["commit"] = sha
                self._event(run, "pull_request", "git", f"Committed {len(files)} file(s) as {sha[:8]} on {ws.branch}",
                            {"commit": sha, "files": files})
            self.publisher.push(ws)
            self._event(run, "pull_request", "git", f"Pushed {ws.branch} to GitHub", {"branch": ws.branch})
            ticket_url = (run.get("ticket") or {}).get("url")
            pr = self.publisher.open_pr(ws, f"{run['title']} (AB#{run['ticket_id']})", pr_body(run, ticket_url))
            im["pr"] = {**pr, "created_by": actor, "created_at": time.time()}
            self._event(run, "pull_request", "pr", f"Pull request #{pr.get('number')} opened by {actor or 'automation'}: {pr['url']}",
                        {"url": pr["url"], "number": pr.get("number")})
            self._done(run, "pull_request", url=pr["url"])
            run["state"] = "pr_created"
            self.store.save_run(run)
        except Exception as e:
            self._fail(run, "pull_request", str(e), state="needs_review")
            raise
        self._stage(run, "ticket_update")
        try:
            if self.boards is None:
                raise RuntimeError("no Azure Boards client configured")
            self.boards.comment(int(run["ticket_id"]), ticket_update_html(run))
            self._event(run, "ticket_update", "ticket", f"Work item #{run['ticket_id']} updated with the PR, tests, risk and plan deviations")
            self._done(run, "ticket_update")
        except Exception as e:   # the PR exists; report the ticket failure without undoing it
            run["stages"]["ticket_update"].update({"status": "failed", "error": str(e)})
            self._event(run, "ticket_update", "error", f"Could not update work item #{run['ticket_id']}: {e}")
        self.store.save_run(run)

    # ── step 3: verification ───────────────────────────────────
    def _compile(self, root: Path, module: str) -> tuple[int, str]:
        from .testrunner import java_env
        p = subprocess.run(["mvn", "-B", "-q", "-o", "-pl", module, "-am", "test-compile", "-Dmaven.test.skip=false",
                            "-DskipTests=false"], cwd=root, capture_output=True, text=True, timeout=900,
                           env=java_env(os.environ.get("CI_JAVA_HOME")))
        return p.returncode, p.stdout + p.stderr

    def step_testing(self, run: dict, ws: ws_mod.Workspace, label: str = "") -> dict:
        """compile → targeted tests (test classes the change touched) → the whole service suite, vs the baseline."""
        self._stage(run, "testing")
        mod = run["implementation"]["slice"]["module"]
        drift = run["implementation"]["baseline"]["build_drift"]
        base = run["implementation"]["baseline"]["modules"].get(mod, {}).get("results", [])
        rounds = run["implementation"].setdefault("test_rounds", [])
        tag = f" ({label})" if label else ""
        compiler = getattr(self, "compiler", None) or self._compile
        rc, out = compiler(ws.path, mod)
        ws.restore(drift)
        if rc != 0:
            errs = [l for l in out.splitlines() if "[ERROR]" in l and ".java" in l][:20]
            rnd = {"label": label or "initial", "compile": False, "compile_errors": errs}
            rounds.append(rnd)
            self._event(run, "testing", "tests", f"Compile failed{tag}: {len(errs)} error(s)", {"errors": errs})
            self._done(run, "testing")
            return {"ok": False, "reason": "the code does not compile", "compile_errors": errs, "failures": []}
        self._event(run, "testing", "tests", f"Compile OK{tag}")
        touched = sorted({Path(f).stem for f in ws.changed_files() if "/src/test/" in f and f.endswith(".java")
                          and f not in drift and f.startswith(mod + "/")})
        targeted = None
        if touched:
            res = self.runner(ws.path, mod, touched)
            ws.restore(drift)
            targeted = classify(base, res["results"])
            self._event(run, "testing", "tests", f"Targeted tests{tag} ({', '.join(touched)}): "
                        f"{targeted['counts']['passed'] + targeted['counts']['fixed']} passed, {targeted['blocking']} new failure(s), "
                        f"{targeted['counts']['preexisting']} pre-existing", {"counts": targeted["counts"],
                        "tests": [c for c in touched]})
        res = self.runner(ws.path, mod, None)
        ws.restore(drift)
        full = classify(base, res["results"])
        k = full["counts"]
        rnd = {"label": label or "initial", "compile": True, "targeted": touched,
               "targeted_counts": targeted["counts"] if targeted else None, "counts": k, "blocking": full["blocking"],
               "summary": summarize(res["results"]),
               "failures": [{"kind": kind, "class": r["class"], "name": r["name"], "message": (r.get("message") or "")[:400]}
                            for kind in ("regression", "new_test", "changed") for r in full[kind]][:20],
               "fixed": [f"{r['class'].split('.')[-1]}.{r['name']}" for r in full["fixed"]],
               "inherited": [{"class": r["class"], "name": r["name"], "message": (r.get("message") or "")[:300]}
                             for r in full["inherited"]],
               "environment": [f"{r['class'].split('.')[-1]}.{r['name']}" for r in full["environment"]]}
        rounds.append(rnd)
        self._event(run, "testing", "tests", f"{mod} suite{tag}: {k['passed'] + k['fixed']} passed, {full['blocking']} new "
                    f"failure(s) ({k['regression']} regression, {k['new_test']} new test, {k['changed']} changed), "
                    f"{k['preexisting']} pre-existing, {k['inherited']} inherited from broken setup, {k['fixed']} fixed, "
                    f"{k['environment']} environment",
                    {"counts": k, "blocking": full["blocking"]})
        self._done(run, "testing", blocking=full["blocking"])
        ok = full["blocking"] == 0
        return {"ok": ok, "reason": "" if ok else f"{full['blocking']} new test failure(s)", "failures": rnd["failures"],
                "compile_errors": []}

    # ── step 5: graph update + planned vs actual ────────────────
    def step_graph_update(self, run: dict, ws: ws_mod.Workspace) -> dict:
        from .store import structural_diff
        self._stage(run, "graph_update")
        im = run["implementation"]
        g = self.store.load_graph()
        drift = set(im["baseline"]["build_drift"])
        actual_files = [f for f in ws.changed_files() if f not in drift]
        if self.indexer is None:
            raise RuntimeError("no indexer configured for the graph update")
        bg = self.indexer.graph_for_worktree(ws.path)
        d = structural_diff(g, bg)
        touched = set(actual_files)
        changed_ids = set(d["nodes_added"]) | set(d["nodes_modified"])
        pick = lambda graph, ids, kinds: sorted(i for i in ids if graph.nodes[i].kind in kinds and graph.nodes[i].file in touched)
        actual = {
            "files": actual_files,
            "classes_added": pick(bg, d["nodes_added"], {"class"}),
            "classes_modified": pick(bg, d["nodes_modified"], {"class"}),
            "methods_added": pick(bg, d["nodes_added"], {"method"}),
            "endpoints_added": sorted(i for i in d["nodes_added"] if bg.nodes[i].kind == "endpoint"),
            "tables_added": sorted(i for i in d["nodes_added"] if bg.nodes[i].kind == "table"),
            "tests_added": pick(bg, d["nodes_added"], {"test_method"}),
            "test_classes_added": pick(bg, d["nodes_added"], {"test"}),
            "edges_added": len(d["edges_added"]), "edges_removed": len(d["edges_removed"]),
        }
        # a class counts as modified when its file changed (method bodies change without changing structure)
        actual["classes_modified"] = sorted({c for f in actual_files for c in g.children(f"file:{f}")
                                             if g.nodes[c].kind == "class" and c in bg.nodes})
        sl = im["slice"]
        steps = [st for st in run["plan"]["steps"] if st["n"] in sl["steps"]]
        planned_files = set(sl["planned_files"])
        planned_classes = sorted({c for f in planned_files for c in g.children(f"file:{f}") if g.nodes[c].kind == "class"}
                                 | {f"new:{a['id']}" for a in run["scope"]["additions"] if a["kind"] == "class"})
        planned_tests = [c for c in run.get("test_plan", {}).get("cases", [])
                         if (g.nodes.get(c["test_class"]) and g.nodes[c["test_class"]].module == sl["module"])
                         or c["test_class"].startswith(sl["module"])]
        audit = {f["path"]: f for f in im.get("scope_audit", {}).get("findings", [])}
        unexpected = []
        for f in actual_files:
            if f in planned_files:
                continue
            reason = ("test file in the changed service (tests are expected)" if "/src/test/" in f
                      else "; ".join(audit[f]["reasons"]) if f in audit else "not listed in the approved plan")
            unexpected.append({"file": f, "explanation": reason, "review": "/src/test/" not in f})
        not_done = [{"file": f, "explanation": "planned but not changed"} for f in sorted(planned_files - set(actual_files))]
        agent_notes = {x["n"]: x["why"] for x in im.get("agent", {}).get("result", {}).get("steps_not_done", [])}
        for st in steps:
            if st["n"] in agent_notes:
                not_done.append({"step": st["n"], "explanation": agent_notes[st["n"]]})
        n_classes = len(set(actual["classes_added"]) | set(actual["classes_modified"]))
        pva = {"expected": {"files": len(planned_files), "classes": len(planned_classes), "tests": len(planned_tests)},
               "actual": {"files": len(actual_files), "classes": n_classes, "tests": len(actual["tests_added"])},
               "unexpected": unexpected, "not_done": not_done, "deferred_steps": sl["deferred"]}
        actual["nodes"] = [{"id": i, "kind": bg.nodes[i].kind, "name": bg.nodes[i].name, "module": bg.nodes[i].module,
                            "file": bg.nodes[i].file, "line": bg.nodes[i].line_start}
                           for i in actual["classes_added"] + actual["endpoints_added"] + actual["test_classes_added"]
                           + actual["tests_added"][:20]]
        im["actual"], im["planned_vs_actual"] = actual, pva
        im["branch_graph"] = {"nodes_added": len(d["nodes_added"]), "nodes_modified": len(d["nodes_modified"]),
                              "nodes_removed": len(d["nodes_removed"]), "edges_added": len(d["edges_added"]),
                              "edges_removed": len(d["edges_removed"])}
        e, a = pva["expected"], pva["actual"]
        self._event(run, "graph_update", "graph", f"Branch graph: +{len(d['nodes_added'])} nodes, ~{len(d['nodes_modified'])} "
                    f"modified, -{len(d['nodes_removed'])} removed; {len(actual['endpoints_added'])} new endpoint(s), "
                    f"{len(actual['tests_added'])} new test(s)", {"lit": [x for x in actual["classes_modified"] if x in g.nodes]})
        self._event(run, "graph_update", "compare", f"Planned vs actual: expected {e['files']} files, {e['classes']} classes, "
                    f"{e['tests']} tests; actual {a['files']} files, {a['classes']} classes, {a['tests']} tests; "
                    f"{len(unexpected)} unplanned file(s), {len(not_done)} planned item(s) not done", pva)
        self._done(run, "graph_update")
        return pva

    # ── step 4: repair ─────────────────────────────────────────
    def step_repair(self, run: dict, ws: ws_mod.Workspace, verdict: dict, attempt: int, label: str = "Repair") -> bool:
        spent = run["implementation"].get("cost_usd", 0)
        if spent + REPAIR_BUDGET_USD > IMPL_BUDGET_USD:
            self._event(run, "repair", "gate", f"No repair attempt {attempt}: the Phase 2 budget (${IMPL_BUDGET_USD:.2f}) "
                        f"would be exceeded (spent ${spent:.2f})")
            verdict["reason"] += "; repair budget exhausted"
            return False
        self._stage(run, "repair")
        self._event(run, "repair", "repair", (f"Repair attempt {attempt}/{MAX_REPAIRS}" if label == "Repair" else label)
                    + f": {verdict['reason']}",
                    {"attempt": attempt, "failures": verdict["failures"][:10], "compile_errors": verdict["compile_errors"][:10]})
        prompt = json.dumps({"attempt": attempt, "service": run["implementation"]["slice"]["module"],
                             "approved_steps": run["implementation"]["slice"]["steps"],
                             "compile_errors": verdict["compile_errors"], "new_failures": verdict["failures"],
                             "reviewer_instructions": verdict.get("reviewer_instructions"),
                             "remaining_steps": verdict.get("remaining_steps"), "scope_flags": verdict.get("scope_flags"),
                             "your_earlier_summary": run["implementation"].get("agent", {}).get("result", {}).get("summary")})
        before = self._file_hashes(ws, run)
        out = self.agent(run, ws, prompt, repair=True) if _accepts_repair(self.agent) else self.agent(run, ws, prompt)
        res, meta = out["result"], out["meta"]
        if not res.get("summary"):
            after = self._file_hashes(ws, run)
            touched = sorted(f for f in set(before) | set(after) if before.get(f) != after.get(f))
            ended = "reached its usage cap" if meta.get("subtype") == "error_max_budget_usd" else "ended without a summary"
            res["summary"] = (f"Agent {ended}. From the diff: changed " + ", ".join(Path(f).name for f in touched)
                              if touched else f"Agent {ended} without changing any file.")
        run["implementation"]["cost_usd"] = round(spent + (meta.get("cost_usd") or 0), 4)
        run["implementation"].setdefault("repairs", []).append({"attempt": attempt, "trigger": verdict, "result": res, "meta": meta})
        audit = self.audit_diff(run, ws)
        run["implementation"]["scope_audit"] = audit
        self._event(run, "repair", "llm", f"{label} {attempt}: {res.get('summary', '')[:200]} (${meta.get('cost_usd') or 0:.2f})",
                    {"meta": meta, "lit": audit["lit"]})
        self._done(run, "repair", attempts=attempt)
        return True

    def progress_from_diff(self, run: dict, ws: ws_mod.Workspace, steps: list[dict], res: dict) -> dict:
        changed = set(ws.changed_files()) - set(run["implementation"]["baseline"]["build_drift"])
        done, not_done = [], []
        for st in steps:
            files = [f for f in st["files"] + st["new_files"] if "/" in f]
            hit = [f for f in files if f in changed]
            if files and len(hit) == len(files):
                done.append(st["n"])
            else:
                missing = [f.split("/")[-1] for f in files if f not in changed]
                not_done.append({"n": st["n"], "why": "agent stopped at its usage cap; not changed: " + ", ".join(missing)[:250]})
        tests = sorted({Path(f).stem for f in changed if "/src/test/" in f})
        return {"summary": f"Agent stopped at its usage cap. From the diff: {len(done)} of {len(steps)} steps fully done; "
                           f"{len(changed)} file(s) changed.", "steps_done": done, "steps_not_done": not_done,
                "tests_added": tests, "notes": ["summary derived from the git diff (agent hit its budget cap)"]}

    def _file_hashes(self, ws: ws_mod.Workspace, run: dict) -> dict[str, str]:
        import hashlib
        drift = set(run["implementation"]["baseline"]["build_drift"])
        out = {}
        for f in ws.changed_files():
            if f not in drift and (ws.path / f).is_file():
                out[f] = hashlib.sha1((ws.path / f).read_bytes()).hexdigest()
        return out

    def agent_prompt(self, run: dict, sl: dict, steps: list[dict]) -> str:
        mod = sl["module"]
        g = self.store.load_graph()

        def case_module(c):
            for ref in (c["test_class"], c["target"]):
                if ref in g.nodes:
                    return g.nodes[ref].module
            return mod if c["target"].startswith("new:") else None
        cases = [c for c in run.get("test_plan", {}).get("cases", []) if case_module(c) == mod][:10]
        base_results = run["implementation"]["baseline"]["modules"].get(mod, {}).get("results", [])
        failing = [f"{r['class'].split('.')[-1]}.{r['name']}" for r in base_results if r["status"] in ("failed", "error")]
        per_class: dict[str, list[int]] = {}
        for r in base_results:
            c = per_class.setdefault(r["class"].split(".")[-1], [0, 0])
            c[0] += r["status"] in ("failed", "error")
            c[1] += 1
        broken = {k: f"{v[0]} of {v[1]} tests already failing" for k, v in per_class.items() if v[0]}
        facts = module_facts(self.store.load_graph(), Path(run["implementation"]["worktree"]), mod)
        facts.pop("exception_handlers", None)  # the agent can read the file itself; keep the prompt small
        return json.dumps({
            "ticket": {"id": run["ticket_id"], "title": run["title"]},
            "service": mod,
            "approved_steps": [{k: s[k] for k in ("n", "title", "description", "files", "new_files", "new_endpoints")} for s in steps],
            "deferred_steps_do_not_implement": sl["deferred"],
            "approved_test_cases": [{k: c[k] for k in ("id", "level", "title", "test_class", "test_class_exists", "given", "when", "then")}
                                    for c in cases],
            "pre_existing_failures_do_not_fix": failing,
            "broken_test_classes": {"classes": broken,
                                    "rule": "Do not add new tests to these classes: their setup is already broken, so new "
                                            "tests there fail for reasons unrelated to your change. Put new tests in a "
                                            "healthy test class of the same layer (e.g. a controller slice test)."},
            "module_facts": facts,
        })

    def _claude_agent(self, run: dict, ws: ws_mod.Workspace, prompt: str, repair: bool = False) -> dict:
        cfg_dir = self.data_dir / "agent" / run["id"]
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg = cfg_dir / "mcp.json"
        cfg.write_text(json.dumps({"mcpServers": {"ci": {
            "command": sys.executable, "args": ["-I", str(Path(__file__).with_name("agent_tools.py"))],
            "env": {"CI_DATA_DIR": str(self.data_dir), "CI_RUN_ID": run["id"], "PATH": os.environ.get("PATH", ""),
                    **({"CI_JAVA_HOME": os.environ["CI_JAVA_HOME"]} if os.environ.get("CI_JAVA_HOME") else {})}}}}))
        cmd = ["claude", "-p", "--model", AGENT_MODEL, "--tools", "", "--mcp-config", str(cfg), "--strict-mcp-config",
               "--allowedTools", ",".join(f"mcp__ci__{t}" for t in AGENT_TOOLS), "--no-session-persistence",
               "--output-format", "json", "--json-schema", json.dumps(AGENT_SCHEMA),
               "--system-prompt", REPAIR_SYSTEM if repair else AGENT_SYSTEM,
               "--max-budget-usd", str(REPAIR_BUDGET_USD if repair else AGENT_BUDGET_USD)]
        p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=2400, cwd=cfg_dir)
        try:
            d = json.loads(p.stdout)
        except json.JSONDecodeError:
            raise RuntimeError(f"agent produced no result: {(p.stdout or p.stderr)[-500:]}")
        meta = {"model": AGENT_MODEL, "cost_usd": d.get("total_cost_usd"), "num_turns": d.get("num_turns"),
                "duration_s": round((d.get("duration_ms") or 0) / 1000, 1), "subtype": d.get("subtype")}
        res = d.get("structured_output") or {"summary": (str(d["result"])[:800] if d.get("result") else ""),
                                             "steps_done": [], "steps_not_done": [], "tests_added": [],
                                             "notes": [f"agent ended with {d.get('subtype')}"]}
        return {"result": res, "meta": meta}

    def audit_diff(self, run: dict, ws: ws_mod.Workspace) -> dict:
        g = self.store.load_graph()
        guard = ScopeGuard(g, run)
        drift = set(guard.drift)
        files = [f for f in ws.changed_files() if f not in drift]
        findings = []
        for f in files:
            new = (ws.path / f).read_text(errors="replace") if (ws.path / f).exists() else ""
            old = subprocess.run(["git", "-C", str(ws.path), "show", f"{ws.base_commit}:{f}"], capture_output=True,
                                 text=True).stdout
            v = guard.check(f, old, new)
            if v["decision"] != "allow":
                findings.append(v)
        lit = [c for f in files for c in g.children(f"file:{f}") if g.nodes[c].kind in ("class", "test")]
        return {"files": files, "findings": findings, "lit": lit}

    # ── helpers ────────────────────────────────────────────────
    def _event(self, run, stage, type_, message, data=None):
        return self.store.add_event(run["id"], stage, type_, message, data)

    def _stage(self, run, name):
        run["stage"] = name
        run["stages"].setdefault(name, {})
        run["stages"][name].update({"status": "running", "started": time.time()})
        self.store.save_run(run)

    def _done(self, run, name, **meta):
        run["stages"][name].update({"status": "done", "finished": time.time(), **meta})
        self.store.save_run(run)

    def _fail(self, run, stage, message, state="failed", trace=None):
        run["stages"].setdefault(stage, {}).update({"status": "failed", "error": message})
        run["state"] = state
        run["implementation"] = {**run.get("implementation", {}), "error": {"stage": stage, "message": message,
                                                                            "trace": (trace or "")[-2000:]}}
        self._event(run, stage, "error", f"{stage} stopped: {message}")
        self.store.save_run(run)
