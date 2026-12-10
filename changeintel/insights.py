"""Insights: compare tickets in Langfuse, find what is consistently expensive, suggest fixes, track decisions.

- The numbers (cost, tokens, calls per agent per ticket) come from Langfuse (langfuse_read.compare).
- The test results come from the engine's own test runs (the quality guard: tests must not get worse).
- Suggestions are written from fixed rules; nothing is changed until a human says yes. A "yes" in Backstage is
  recorded here (data/insights.json) with who said it; the change itself is then made in the repo (agents/,
  skills/, tools) and measured by re-running the compared tickets.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from . import langfuse_read as LR
from .agentic.agents import AGENTS_DIR, load_agent

_lock = threading.Lock()

# what each reason means and the fix we would make for it, per agent where the cause is known
FIXES = {
    ("coder", "reads_a_lot"): {
        "title": "Coder: read less per call",
        "why": "Every model call re-sends the whole conversation, and the coder's file reads (up to 300 lines each) "
               "and patches stay in it, so each call re-reads ~{in_per_call:,.0f} tokens.",
        "change": "read_file returns 120 lines by default instead of 300; the implement-approved-plan skill tells "
                  "the coder to read only the methods it changes (start_line) and to make related edits together.",
        "files": ["changeintel/agent_tools.py", "skills/implement-approved-plan/SKILL.md"],
        "effect": "fewer input tokens per call for the coder"},
    ("qa", "writes_a_lot"): {
        "title": "QA: shorter test strategy, edit instead of rewrite",
        "why": "QA writes ~{out_per_ticket:,.0f} output tokens per ticket: it records the whole test strategy again "
               "in every review fix round.",
        "change": "the write-test-strategy skill asks for one line per case (given/when/then), at most 15 cases, "
                  "and in fix rounds to change only the cases the reviewer flagged.",
        "files": ["skills/write-test-strategy/SKILL.md", "agents/qa.md"],
        "effect": "fewer output tokens for QA, shorter documents for the reviewer to read"},
    ("qa", "reads_a_lot"): None,          # covered by the QA fix above (shorter documents)
    ("reviewer", "many_calls"): {
        "title": "Reviewer: fewer back-and-forth rounds",
        "why": "The reviewer makes ~{calls_per_ticket:.0f} model calls per ticket: up to 2 rounds for each of the "
               "3 documents, re-checking claims with several tools each time.",
        "change": "the review-document skill approves when only non-blocking issues remain, checks only the claims "
                  "that could make the change wrong, and lists every blocking issue in one round.",
        "files": ["skills/review-document/SKILL.md"],
        "effect": "fewer review rounds and calls; fewer fix rounds for analyst, architect and QA"},
}
GENERIC = {
    "reads_a_lot": ("{agent}: read less per call", "re-reads ~{in_per_call:,.0f} tokens per model call",
                    "return shorter tool results to this agent and keep its instructions short"),
    "writes_a_lot": ("{agent}: write less", "writes ~{out_per_ticket:,.0f} output tokens per ticket",
                     "ask for a shorter output format in its skill"),
    "many_calls": ("{agent}: fewer calls", "makes ~{calls_per_ticket:.0f} model calls per ticket",
                   "tighten its skill so it finishes in fewer steps"),
}


def _decisions_path(data_dir: Path) -> Path:
    return data_dir / "insights.json"


def decisions(data_dir: Path) -> dict:
    p = _decisions_path(data_dir)
    try:
        return json.loads(p.read_text()) if p.exists() else {}
    except (OSError, json.JSONDecodeError):
        return {}


def decide(data_dir: Path, suggestion_id: str, decision: str, actor: str, note: str | None = None) -> dict:
    if decision not in ("approved", "rejected", "applied"):
        raise ValueError("decision must be approved, rejected or applied")
    with _lock:
        d = decisions(data_dir)
        d[suggestion_id] = {"status": decision, "by": actor, "at": time.time(), "note": note,
                            "history": (d.get(suggestion_id, {}).get("history") or []) + [
                                {"status": decision, "by": actor, "at": time.time()}]}
        _decisions_path(data_dir).write_text(json.dumps(d, indent=1))
    return d[suggestion_id]


def tests_for(store):
    def get(run_id: str) -> dict | None:
        run = store.get_run(run_id) or {}
        rounds = (run.get("implementation") or {}).get("test_rounds") or []
        if not rounds:
            return None
        last = rounds[-1]
        k = last.get("counts") or {}
        return {"label": last.get("label"), "compiled": bool(last.get("compile")),
                "passed": (k.get("passed") or 0) + (k.get("fixed") or 0), "new_failures": last.get("blocking") or 0,
                "preexisting": k.get("preexisting") or 0, "rounds": len(rounds)}
    return get


def _current_model(agent: str) -> str | None:
    """The model family the agent runs on now (haiku / sonnet / opus). With the LiteLLM gateway on, that is what
    the agent's LiteLLM model points at in the LiteLLM UI."""
    try:
        if not (AGENTS_DIR / f"{agent}.md").exists():
            return None
        m = load_agent(agent).run_model
        from . import llm_gateway
        gw = llm_gateway.get()
        if gw is not None and m.startswith("ci-"):
            m = gw.models().get(m, m)
        return next((f for f in ("haiku", "sonnet", "opus") if f in m), m)
    except Exception:
        return None


def _model_change(name: str) -> str:
    from . import llm_gateway
    if llm_gateway.enabled():
        return (f"LiteLLM UI → Models → ci-{name}: point it at Haiku (your rule: only the code reviewer uses Sonnet).")
    return "fallback_model: haiku in the agent file (your rule: only the code reviewer uses Sonnet)."


def suggestions(cmp: dict, data_dir: Path) -> list[dict]:
    """Rule hits -> suggestions, each with its status (proposed / approved / applied / rejected / kept)."""
    dec = decisions(data_dir)
    out = []
    for a in cmp["agents"]:
        name = a["agent"]
        vals = {"agent": name, "in_per_call": a["input_tokens_per_call"], "out_per_ticket": a["output_tokens_per_ticket"],
                "calls_per_ticket": a["calls_per_ticket"]}
        for reason in a["reasons"]:
            sid = f"{name}:{reason}"
            if reason == "expensive_model":
                now = _current_model(name)
                measured = ", ".join(a["models"])
                if name == "code-reviewer":
                    s = {"title": "Code reviewer stays on Sonnet", "status": "kept",
                         "why": f"Runs on {measured}.", "change": "None: your rule is that only the code reviewer uses Sonnet.",
                         "files": [f"agents/{name}.md"], "effect": "—"}
                    if a["consistently_high"]:      # keep Sonnet, but make each Sonnet review count
                        rid = "code-reviewer:rounds"
                        out.append({"id": rid, "agent": name, "reason": "many_rounds",
                                    "title": "Code reviewer: get it right before the Sonnet review",
                                    "why": f"The code reviewer is {a['share']:.0%} of the cost and runs about "
                                           f"{a['calls_per_ticket']:.0f} calls per run: the first review is usually "
                                           "rejected (mostly missing tests from the plan), so every run pays for two "
                                           "Sonnet reviews.",
                                    "change": "Before handing over, the coder checks its own diff against the plan's "
                                              "test list (implement-approved-plan skill); round 2 of the code review "
                                              "gets only the previous issues and the diff since round 1 (review-code "
                                              "skill) instead of the whole change again.",
                                    "files": ["skills/implement-approved-plan/SKILL.md", "skills/review-code/SKILL.md",
                                              "changeintel/implement.py"],
                                    "effect": "fewer rejected first reviews, smaller second reviews; Sonnet stays",
                                    "status": (dec.get(rid) or {}).get("status", "proposed"),
                                    "consistently_high": True, "avg_cost_usd": a["avg_cost_usd"], "share": a["share"],
                                    "decided_by": (dec.get(rid) or {}).get("by"), "decided_at": (dec.get(rid) or {}).get("at"),
                                    "check": "Re-run #" + " and #".join(cmp["tickets"]) + ": cost should drop and tests "
                                             "must not get worse (passed not lower, new failures not higher)."})
                else:
                    s = {"title": f"{name}: use Haiku instead of Sonnet",
                         "status": "applied" if now == "haiku" else "proposed",
                         "why": f"Was measured on {measured}; Sonnet costs several times more per token than Haiku.",
                         "change": _model_change(name),
                         "files": [f"agents/{name}.md"], "effect": f"lower cost for {name}; re-run to check tests"}
            else:
                fix = FIXES.get((name, reason), "generic")
                if fix is None:
                    continue
                if fix == "generic":
                    t, w, c = GENERIC[reason]
                    fix = {"title": t, "why": w, "change": c, "files": [f"agents/{name}.md"], "effect": "lower cost"}
                s = {k: (v.format(**vals) if isinstance(v, str) else v) for k, v in fix.items()}
                s["status"] = (dec.get(sid) or {}).get("status", "proposed")
            s.update(id=sid, agent=name, reason=reason, consistently_high=a["consistently_high"],
                     avg_cost_usd=a["avg_cost_usd"], share=a["share"],
                     decided_by=(dec.get(sid) or {}).get("by"), decided_at=(dec.get(sid) or {}).get("at"),
                     check="Re-run #" + " and #".join(cmp["tickets"]) + ": cost should drop and tests must not get "
                           "worse (passed not lower, new failures not higher).")
            out.append(s)
    for t, w in cmp["waste"].items():
        cols = [c for c in cmp["columns"] if c["ticket"] == t]
        total = sum(c["cost_usd"] for c in cols) + w
        if total and w / total > LR.WASTE_SHARE:
            sid = f"waste:{t}"
            out.append({"id": sid, "agent": "—", "reason": "waste", "title": f"#{t}: money lost in failed or paused runs",
                        "why": f"${w:.2f} of #{t} went to sessions that failed or paused.",
                        "change": "look at why those sessions failed (usage limit, errors) before re-running",
                        "files": [], "effect": "less waste", "status": (dec.get(sid) or {}).get("status", "proposed"),
                        "consistently_high": False, "avg_cost_usd": w, "share": w / total, "check": "—"})
    order = {"proposed": 0, "approved": 1, "applied": 2, "kept": 3, "rejected": 4}
    out.sort(key=lambda s: (order.get(s["status"], 9), -s["avg_cost_usd"]))
    return out


def insights(store, data_dir: Path, tickets: list[str]) -> dict:
    cmp = LR.compare(tickets, tests_for(store))
    cmp["suggestions"] = suggestions(cmp, data_dir)
    cmp["current_models"] = {p.stem: _current_model(p.stem) for p in sorted(AGENTS_DIR.glob("*.md")) if p.stem != "README"}
    return cmp
