"""Insights: rules on Langfuse numbers -> suggestions; decisions are recorded, nothing changes by itself."""
from __future__ import annotations

from changeintel import insights as I


def cmp_fixture():
    def agent(name, models, cost, share, in_call=1000, out_t=1000, calls_t=5, flags=("top3_in_every_ticket",)):
        reasons = []
        if any("sonnet" in m for m in models):
            reasons.append("expensive_model")
        if in_call > 30_000:
            reasons.append("reads_a_lot")
        if out_t > 50_000:
            reasons.append("writes_a_lot")
        if calls_t > 25:
            reasons.append("many_calls")
        return {"agent": name, "models": models, "cells": {}, "avg_cost_usd": cost, "share": share,
                "input_tokens_per_call": in_call, "output_tokens_per_ticket": out_t, "calls_per_ticket": calls_t,
                "flags": list(flags), "reasons": reasons, "consistently_high": bool(flags)}
    return {"tickets": ["14", "15"], "columns": [{"ticket": "14", "cost_usd": 1.0}, {"ticket": "15", "cost_usd": 0.5}],
            "waste": {"14": 0.2, "15": 0.0},
            "agents": [agent("coder", ["claude-sonnet-5-5"], 0.5, 0.4, in_call=48_000),
                       agent("code-reviewer", ["claude-sonnet-5-5"], 0.2, 0.15),
                       agent("qa", ["claude-haiku-5-5"], 0.07, 0.07, in_call=40_000, out_t=96_000, flags=()),
                       agent("reviewer", ["claude-haiku-5-5"], 0.03, 0.03, calls_t=44, flags=())]}


def test_rules_become_suggestions_with_status(tmp_path):
    out = {s["id"]: s for s in I.suggestions(cmp_fixture(), tmp_path)}
    assert out["coder:expensive_model"]["status"] == "applied"           # agents/coder.md is on haiku now
    assert out["code-reviewer:expensive_model"]["status"] == "kept"      # the user's rule
    assert out["code-reviewer:rounds"]["status"] == "proposed"           # but it still gets a way to cost less
    assert out["coder:reads_a_lot"]["status"] == "proposed" and "48,000" in out["coder:reads_a_lot"]["why"]
    assert out["qa:writes_a_lot"]["files"] == ["skills/write-test-strategy/SKILL.md", "agents/qa.md"]
    assert "qa:reads_a_lot" not in out                                    # folded into the QA fix
    assert out["reviewer:many_calls"]["status"] == "proposed"
    assert out["waste:14"]["reason"] == "waste" and "waste:15" not in out   # 0.2 of 1.2 is over 5%
    assert all("tests must not get worse" in s["check"] for s in out.values() if s["reason"] != "waste")


def test_a_yes_is_recorded_with_who_said_it(tmp_path):
    I.decide(tmp_path, "coder:reads_a_lot", "approved", "user:default/reva")
    s = {x["id"]: x for x in I.suggestions(cmp_fixture(), tmp_path)}["coder:reads_a_lot"]
    assert s["status"] == "approved" and s["decided_by"] == "user:default/reva"
    I.decide(tmp_path, "coder:reads_a_lot", "applied", "claude")
    assert I.decisions(tmp_path)["coder:reads_a_lot"]["history"][0]["status"] == "approved"


def test_tests_for_reads_the_last_test_round(tmp_path):
    from changeintel.store import Store
    st = Store(tmp_path / "db.sqlite")
    st.save_run({"id": "r1", "ticket_id": "7", "state": "pr_created", "created_at": 1.0, "implementation": {"test_rounds": [
        {"label": "initial", "compile": True, "blocking": 1, "counts": {"passed": 10}},
        {"label": "after repair 1", "compile": True, "blocking": 0, "counts": {"passed": 11, "fixed": 1, "preexisting": 2}}]}})
    assert I.tests_for(st)("r1") == {"label": "after repair 1", "compiled": True, "passed": 12, "new_failures": 0,
                                     "preexisting": 2, "rounds": 2}
