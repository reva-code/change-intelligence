"""The HTML report: one self-contained file, data embedded safely."""
from changeintel import report as R


def sample():
    run = {"key": "#16 · run 1", "ticket": "16", "run_no": 1, "setup": "current", "start": 1796000000, "cost": 0.6,
           "tests_passed": 65, "new_failures": 0, "agents": {"code reviewer": 0.38, "architect": 0.06}}
    return {"generated_at": "1 December 2026, 10:00", "tickets": [{"id": "16", "title": "Show </script><b>x"}],
            "setups": [{"id": "cfg-1", "kind": "current", "avg_run": 0.6, "runs": 1, "on_sonnet": ["code reviewer"]}],
            "runs": [run], "agent_order": ["code reviewer", "architect"], "ticket_totals": [], "repeats": [],
            "per_agent": [{"agent": "code reviewer", "old": None, "current": 0.38, "input_tokens": 1, "output_tokens": 1, "calls": 1}],
            "suggestions": [], "headline": {"old_avg": None, "current_avg": 0.6, "change_pct": None, "runs": 1,
                                            "new_failures": 0, "top_agent": "code reviewer", "top_share": 63.0},
            "cost_basis": "API-equivalent"}


def test_render_is_one_self_contained_file_with_safe_data():
    page = R.render(sample())
    assert page.startswith("<!doctype html>")
    assert "__DATA__" not in page and "/*__CHART_JS__*/" not in page and "__GENERATED__" not in page
    assert "Chart.js v4.4.1" in page or "Chart=" in page or "chart.js" in page.lower()   # embedded, not fetched
    assert "cdnjs" not in page and "<script src=" not in page
    assert "Show <\\/script><b>x" in page                       # a ticket title cannot close the script tag
    assert page.count("<script>") == 2
