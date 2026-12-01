"""A standalone HTML cost report: `python -m changeintel report`.

Every cost, token and call count comes from Langfuse (langfuse_read / insights); test results come from the engine.
The page is one self-contained file (Chart.js is embedded), so it works offline and can be mailed to anyone.
Each graph has a plain-words "What it shows / What to notice" caption for readers new to the project.
"""
from __future__ import annotations

import html
import json
import time
from pathlib import Path

from . import insights as I
from . import langfuse_read as LR

ASSETS = Path(__file__).resolve().parent / "report_assets"
MAX_AGENTS = 7                         # agents with their own colour; the rest fold into "other"


def _nice(agent: str) -> str:
    return agent.replace("-", " ")


def _kind(path: str) -> str:
    if "/src/test/" in path:
        return "tests"
    if "db/migration" in path or path.endswith(".sql"):
        return "database"
    return "code"


def ticket_changes(store, tickets: list[str]) -> list[dict]:
    """What each ticket changed in the product code: its latest run with a pull request, the files it touched
    (new or changed) and lines added/removed, read from that run's git branch on disk."""
    import os
    import subprocess
    out = []
    runs = sorted(store.list_runs(1000), key=lambda r: r["created_at"])
    for t in tickets:
        with_pr = [store.get_run(r["id"]) for r in runs if r["ticket_id"] == t]
        with_pr = [r for r in with_pr if (r.get("implementation") or {}).get("pr")]
        if not with_pr:
            continue
        run = with_pr[-1]
        im = run["implementation"]
        files: dict[str, dict] = {f: {"path": f, "status": "changed", "added": None, "removed": None}
                                  for f in (im.get("scope_audit") or {}).get("files", [])}
        wt, base, commit = im.get("worktree"), im.get("base_commit"), im.get("commit")
        if wt and base and isinstance(commit, str) and os.path.isdir(wt):
            def git(*args):
                return subprocess.run(["git", "-C", wt, *args], capture_output=True, text=True, timeout=30).stdout
            for line in git("diff", "--numstat", base, commit).splitlines():
                a, d, path = line.split("\t", 2)
                f = files.setdefault(path, {"path": path, "status": "changed"})
                f["added"], f["removed"] = (int(a) if a.isdigit() else 0), (int(d) if d.isdigit() else 0)
            for line in git("diff", "--name-status", base, commit).splitlines():
                st, _, path = line.partition("\t")
                if path in files and st.startswith("A"):
                    files[path]["status"] = "new"
        rows = sorted(files.values(), key=lambda f: ({"code": 0, "tests": 1, "database": 2}[_kind(f["path"])], f["path"]))
        for f in rows:
            f["kind"] = _kind(f["path"])
            f["name"] = f["path"].split("/")[-1]
        last = ((im.get("test_rounds") or [{}])[-1]) or {}
        k = last.get("counts") or {}
        desc = ((run.get("ticket") or {}).get("description") or "").strip()
        why = desc.split(". ")[0].rstrip(".") + "." if desc else ""
        others = [r["implementation"]["pr"]["number"] for r in with_pr[:-1]]
        out.append({"ticket": t, "title": run.get("title"), "why": why, "pr": im["pr"]["number"], "pr_url": im["pr"]["url"],
                    "other_prs": others, "run_no": store.run_number(run["id"]), "files": rows,
                    "added": sum(f.get("added") or 0 for f in rows), "removed": sum(f.get("removed") or 0 for f in rows),
                    "tests_passed": (k.get("passed") or 0) + (k.get("fixed") or 0) if last else None,
                    "new_failures": last.get("blocking") if last else None,
                    "service": (im.get("slice") or {}).get("module")})
    return out


STEP_OF_STAGE = {"ticket": 1, "requirements": 3, "retrieval": 4, "scope": 4, "impact": 4, "plan": 4, "test_plan": 5,
                 "risk": 5, "approval": 6, "branch": 7, "baseline": 7, "implementation": 7, "testing": 9, "repair": 9,
                 "graph_update": 9, "pull_request": 10, "ticket_update": 10}
STATE_TEXT = {"pr_created": "Pull request created", "failed": "Failed", "paused_limit": "Paused at the Claude usage limit",
              "awaiting_answers": "Waiting for answers to the validator's questions",
              "awaiting_approval": "Waiting for approval", "ready_for_pr": "Ready: waiting for someone to create the PR",
              "needs_review": "Needs a person to review", "rejected": "Rejected at approval", "running": "Running",
              "implementing": "Implementing", "testing": "Testing", "repairing": "Repairing", "approved": "Approved"}


def _who(actor: str | None) -> str | None:
    if not actor:
        return None
    a = actor.replace("user:development/", "").replace("user:default/", "")
    return a.replace("guest", "you (Backstage guest login)")


def _run_agent_costs(ticket: str) -> dict[str, dict[str, float]]:
    """run_id -> {agent: cost}: Langfuse's sums per (trace, agent), grouped by the run each trace belongs to."""
    roots = LR._dedupe_roots(LR.observations(sessionId=f"ticket-{ticket}", isRootObservation="true",
                                             fields="core,basic,metadata"))
    run_of = {t: (o.get("metadata") or {}).get("run_id") for t, o in roots.items()}
    out: dict[str, dict[str, float]] = {}
    for r in LR.metrics([("totalCost", "sum")], ["traceId", "name"],
                        [("sessionId", "=", f"ticket-{ticket}", "string"), ("type", "=", "GENERATION", "string")]):
        rid = run_of.get(r["traceId"])
        if rid and r.get("name"):
            d = out.setdefault(rid, {})
            d[r["name"]] = d.get(r["name"], 0.0) + (r.get("sum_totalCost") or 0)
    return out


def ticket_flows(store, tickets: list[str]) -> list[dict]:
    """For each ticket, every run as the 10 workflow steps with their real status, people, details and cost."""
    flows = []
    all_runs = sorted(store.list_runs(1000), key=lambda r: r["created_at"])
    for t in tickets:
        runs = [store.get_run(r["id"]) for r in all_runs if r["ticket_id"] == t]
        if not runs:
            continue
        try:
            costs = _run_agent_costs(t)
        except LR.LangfuseUnavailable:
            costs = {}
        out_runs = []
        for run in runs:
            out_runs.append(_run_flow(store, run, costs.get(run["id"], {})))
        flows.append({"ticket": t, "title": runs[-1].get("title") or (runs[-1].get("ticket") or {}).get("title"),
                      "url": (runs[-1].get("ticket") or {}).get("url"), "runs": out_runs})
    return flows


def _run_flow(store, run: dict, agent_cost: dict[str, float]) -> dict:
    events = store.events(run["id"])
    ts0 = events[0]["ts"] if events else run["created_at"]
    stages = run.get("stages") or {}
    state = run.get("state") or ""
    err = run.get("error") if isinstance(run.get("error"), dict) else {}
    arts = run.get("artifacts") or {}
    im = run.get("implementation") or {}
    gate = next((g for g in run.get("gates", []) if g.get("gate") == "analysis"), {})
    old_pipeline = not arts and run.get("engine") != "agent"

    stop_step, stop_kind = None, None              # where the run ended early, and how
    if state == "failed":
        stop_step, stop_kind = STEP_OF_STAGE.get(err.get("stage") or run.get("stage") or "ticket", 1), "failed"
    elif state == "paused_limit":
        stop_step, stop_kind = STEP_OF_STAGE.get(run.get("stage") or "requirements", 3), "paused"
    elif state == "awaiting_answers":
        stop_step, stop_kind = 2, "waiting"
    elif state == "awaiting_approval":
        stop_step, stop_kind = 6, "waiting"
    elif state == "rejected":
        stop_step, stop_kind = 6, "failed"
    elif state == "ready_for_pr":
        stop_step, stop_kind = 10, "waiting"
    elif state in ("running", "implementing", "testing", "repairing", "publishing", "approved"):
        stop_step, stop_kind = STEP_OF_STAGE.get(run.get("stage") or "ticket", 1), "running"

    # a run that failed or paused stopped at the last step that actually did work (had a cost), if that is later
    step_agents = {2: ("validator",), 3: ("analyst",), 4: ("architect",), 5: ("qa",), 7: ("coder",), 8: ("code-reviewer",)}
    worked = [n for n, names in step_agents.items() if sum(agent_cost.get(x, 0) for x in names) > 0]
    if stop_kind in ("failed", "paused") and worked and max(worked) > stop_step:
        stop_step = max(worked)

    def status(n: int, done: bool) -> str:
        if stop_step is not None:
            if n == stop_step:
                return stop_kind
            if n > stop_step:
                return "not reached"
        return "done" if done else "not reached"

    def doc(name: str) -> tuple[str | None, list[str]]:
        a = arts.get(name) or {}
        rounds = [f"review round {x['round']}: {'approved' if x['verdict'] == 'APPROVED' else 'rejected'}"
                  for x in a.get("reviews", [])]
        st = {"approved": "approved by the reviewer", "open-issues": "rejected twice: issues passed to the approver",
              "rejected": "rejected", "draft": "written"}.get(a.get("status"))
        return st, rounds

    cost = lambda *names: round(sum(agent_cost.get(n, 0.0) for n in names), 4) or None  # noqa: E731
    steps = []
    t = run.get("ticket") or {}
    steps.append({"n": 1, "title": "Ticket received", "who": "You", "status": status(1, bool(t)),
                  "details": [f"#{run['ticket_id']} {t.get('title') or run.get('title') or ''}".strip()], "cost": None})
    v = run.get("validation") or {}
    clar = run.get("clarifications") or {}
    vd = []
    if v:
        vd.append({"clear": "ticket is clear", "needs_answers": "needs answers"}.get(v.get("verdict"), v.get("verdict") or ""))
        for q in v.get("questions", []):
            a = clar.get(q["id"])
            vd.append(f"{q['id']}{' (blocking)' if q.get('blocking') else ''}: {q['question']}"
                      + (f" → answered by {_who(a.get('by'))}: {a.get('answer')}" if a else " → not answered"))
    elif old_pipeline:
        vd.append("not part of the older pipeline used for this run")
    steps.append({"n": 2, "title": "Check the ticket", "who": "AI · validator",
                  "status": "skipped" if old_pipeline else status(2, bool(v)), "details": vd, "cost": cost("validator")})
    for n, name, title, who, agents, stage_keys in (
            (3, "functional-spec", "What 'done' means", "AI · analyst", ("analyst",), ("requirements",)),
            (4, "technical-design", "Plan the change", "AI · architect", ("architect",), ("scope", "plan")),
            (5, "test-strategy", "Plan the tests", "AI · QA", ("qa",), ("test_plan",))):
        st, rounds = doc(name)
        done = bool(arts.get(name)) or all((stages.get(k) or {}).get("status") == "done" for k in stage_keys)
        details = ([st] if st else []) + rounds
        if n == 3 and run.get("requirements"):
            details.append(f"{len(run['requirements'].get('requirements', []))} acceptance items")
        if n == 4 and run.get("plan"):
            details.append(f"{len(run['plan'].get('steps', []))} plan steps")
        if n == 5 and run.get("test_plan"):
            details.append(f"{len(run['test_plan'].get('cases', []))} test cases")
        if n == 5 and run.get("risk"):
            details.append(f"risk {run['risk'].get('level')} ({run['risk'].get('score')})")
        steps.append({"n": n, "title": title, "who": who, "status": status(n, done), "details": details,
                      "cost": cost(*agents)})
    rev = cost("reviewer")
    if rev:
        reached = [x for x in steps if x["n"] >= 3 and x["status"] != "not reached"] or [steps[2]]
        reached[-1]["details"].append(f"document reviewer, all documents so far: ${rev:.3f}")
    gd = []
    if gate.get("status") in ("approved", "rejected"):
        gd.append(f"{gate['status']} by {_who(gate.get('decided_by'))}")
        if gate.get("comment"):
            gd.append(gate["comment"])
    steps.append({"n": 6, "title": "Approve the plan", "who": "You",
                  "status": "failed" if gate.get("status") == "rejected" else status(6, gate.get("status") == "approved"),
                  "details": gd, "cost": None, "at": gate.get("decided_at")})
    files = (im.get("scope_audit") or {}).get("files", [])
    ad = []
    if im:
        if im.get("started_by"):
            ad.append(f"started by {_who(im.get('started_by'))}")
        if im.get("branch"):
            ad.append(f"branch {im['branch']}")
        if files:
            ad.append(f"{len(files)} files changed")
    steps.append({"n": 7, "title": "Write the code", "who": "AI · coder", "status": status(7, bool(files)),
                  "details": ad, "cost": cost("coder")})
    cr = im.get("code_reviews") or []
    crd = [f"round {r['round']}: {'approved' if r['verdict'] == 'APPROVED' else 'rejected'}"
           + (f" ({r['issues'][0].get('issue', '')[:110]})" if r.get("issues") and r["verdict"] != "APPROVED" else "")
           for r in cr]
    steps.append({"n": 8, "title": "Review the code", "who": "AI · code reviewer",
                  "status": "skipped" if im and not cr else status(8, bool(cr) and cr[-1]["verdict"] == "APPROVED"),
                  "details": crd or (["no code review in this run's pipeline"] if im and not cr else []),
                  "cost": cost("code-reviewer")})
    tr = im.get("test_rounds") or []
    td = []
    if tr:
        k = tr[-1].get("counts") or {}
        td.append(f"{(k.get('passed') or 0) + (k.get('fixed') or 0)} passed, {tr[-1].get('blocking') or 0} new failures")
        if k.get("preexisting"):
            td.append(f"{k['preexisting']} were already failing before the change")
        if im.get("repairs"):
            td.append(f"{len(im['repairs'])} fix round(s) before this result")
    steps.append({"n": 9, "title": "Run the tests", "who": "Engine",
                  "status": status(9, bool(tr) and not (tr[-1].get("blocking") or 0)), "details": td, "cost": None})
    pr = im.get("pr") or {}
    steps.append({"n": 10, "title": "Create the pull request", "who": "You", "status": status(10, bool(pr)),
                  "details": ([f"pull request #{pr['number']}", f"by {_who(pr.get('created_by'))}"] if pr else []),
                  "url": pr.get("url"), "cost": None})
    if stop_kind in ("failed", "paused"):
        why = run.get("limit_message") if stop_kind == "paused" else (err.get("message") or "")
        for s_ in steps:
            if s_["n"] == stop_step and why:
                s_["details"].append(why[:220])
    cfg = (run.get("agent_config") or {}).get("id")
    return {"run_id": run["id"], "run_no": store.run_number(run["id"]), "state": state,
            "state_text": STATE_TEXT.get(state, state), "started": ts0,
            "ended": events[-1]["ts"] if events else None, "setup": "current" if cfg else "old",
            "cost": round(sum(agent_cost.values()), 4), "orchestrator_cost": cost("orchestrator"),
            "error": (run.get("limit_message") if state == "paused_limit" else err.get("message")) or None,
            "steps": steps}


def collect(store, data_dir: Path, tickets: list[str]) -> dict:
    ins = I.insights(store, data_dir, tickets)
    cols = ins["columns"]
    if not cols:
        raise ValueError("no complete runs for these tickets in Langfuse")
    current = ins["current_config"]
    setup_of = {c["key"]: ("current" if c["config"] == current else "old") for c in cols}

    # agent order by cost in the current setup; small ones fold into "other"
    cur_cols = [c["key"] for c in cols if setup_of[c["key"]] == "current"]
    ranked = sorted(ins["agents"], key=lambda a: -sum(a["cells"].get(k, {}).get("cost_usd", 0) for k in cur_cols or [c["key"] for c in cols]))
    named = [a["agent"] for a in ranked[:MAX_AGENTS]]
    order = [_nice(n) for n in named] + (["other"] if len(ranked) > MAX_AGENTS else [])

    def agent_costs(key: str) -> dict:
        out: dict[str, float] = {}
        for a in ins["agents"]:
            name = _nice(a["agent"]) if a["agent"] in named else "other"
            out[name] = out.get(name, 0.0) + a["cells"].get(key, {}).get("cost_usd", 0)
        return out

    runs = [{"key": c["key"], "ticket": c["ticket"], "run_no": c["run_no"], "setup": setup_of[c["key"]],
             "start": c["start"], "cost": c["cost_usd"], "tests_passed": (c.get("tests") or {}).get("passed"),
             "new_failures": (c.get("tests") or {}).get("new_failures"), "agents": agent_costs(c["key"])}
            for c in sorted(cols, key=lambda c: c["start"] or 0)]

    def avg_per_setup(setup: str, field: str) -> dict:
        keys = [r["key"] for r in runs if r["setup"] == setup]
        out = {}
        for a in ins["agents"]:
            if not keys:
                continue
            out[_nice(a["agent"])] = sum(a["cells"].get(k, {}).get(field, 0) for k in keys) / len(keys)
        return out

    per_agent = []
    old_cost, new_cost = avg_per_setup("old", "cost_usd"), avg_per_setup("current", "cost_usd")
    new_in, new_out = avg_per_setup("current", "input_tokens"), avg_per_setup("current", "output_tokens")
    new_calls = avg_per_setup("current", "calls")
    for a in ranked:
        n = _nice(a["agent"])
        if n == "Claude Code internal":
            continue
        per_agent.append({"agent": n, "old": old_cost.get(n), "current": new_cost.get(n, 0),
                          "input_tokens": new_in.get(n, 0), "output_tokens": new_out.get(n, 0),
                          "calls": new_calls.get(n, 0)})

    ticket_totals = []
    for t in tickets:
        s = LR.session(t)
        complete = sum(r["cost"] for r in runs if r["ticket"] == t)
        waste = ins["waste"].get(t, 0.0)
        other = max(0.0, s["total_usd"] - complete - waste)
        ticket_totals.append({"ticket": t, "title": s.get("title"), "total": s["total_usd"], "complete": complete,
                              "waste": waste, "other": other,
                              "runs": sum(1 for r in runs if r["ticket"] == t)})

    repeats = []
    for t in tickets:
        mine = [r for r in runs if r["ticket"] == t and r["setup"] == "current"]
        if len(mine) >= 2:
            repeats.append({"ticket": t, "runs": [{"key": r["key"], "cost": r["cost"], "agents": r["agents"]} for r in mine]})

    setups = []
    for s in ins["setups"]:
        kind = "current" if s["config"] == current else "old"
        models = s.get("models") or {}
        sonnet = sorted(_nice(a) for a, m in models.items() if m != "haiku") if models else ["coder", "architect", "code reviewer"]
        setups.append({"id": s["config"], "kind": kind, "avg_run": s["avg_run_usd"], "runs": len(s["columns"]),
                       "on_sonnet": sonnet})
    old = next((s for s in setups if s["kind"] == "old"), None)
    cur = next((s for s in setups if s["kind"] == "current"), None)
    top_agent = max(ins["agents"], key=lambda a: a["avg_cost_usd"]) if ins["agents"] else None   # current setup
    top = (_nice(top_agent["agent"]), top_agent["share"] * 100) if top_agent else (None, 0)
    return {
        "generated_at": time.strftime("%-d %B %Y, %H:%M"),
        "tickets": [{"id": t, "title": next((x["title"] for x in ticket_totals if x["ticket"] == t), None)} for t in tickets],
        "setups": setups, "runs": runs, "agent_order": order, "per_agent": per_agent,
        "ticket_totals": ticket_totals, "repeats": repeats, "changes": ticket_changes(store, tickets),
        "flows": ticket_flows(store, tickets),
        "suggestions": [{"title": s["title"], "why": s["why"], "change": s["change"], "status": s["status"]}
                        for s in ins["suggestions"] if s["status"] in ("proposed", "approved")],
        "headline": {
            "old_avg": old["avg_run"] if old else None, "current_avg": cur["avg_run"] if cur else None,
            "change_pct": ((cur["avg_run"] - old["avg_run"]) / old["avg_run"] * 100) if old and cur else None,
            "runs": len(runs), "new_failures": sum(r["new_failures"] or 0 for r in runs),
            "top_agent": top[0], "top_share": top[1]},     # the same share Insights shows
        "cost_basis": "API-equivalent: what the same work would cost on the Claude API (the runs used the Claude subscription)",
    }


def render(data: dict) -> str:
    chart_js = (ASSETS / "chart.umd.min.js").read_text()
    payload = json.dumps(data, default=str).replace("</", "<\\/")   # safe inside <script>
    page = (ASSETS / "report.html").read_text()
    return (page.replace("/*__CHART_JS__*/", chart_js)
                .replace("__DATA__", payload)
                .replace("__GENERATED__", html.escape(data["generated_at"])))


def write(store, data_dir: Path, tickets: list[str], out: Path) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(collect(store, data_dir, tickets)))
    return out
