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
