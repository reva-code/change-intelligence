from changeintel.indexer import Indexer
import json
import textwrap

import pytest

from changeintel.github import git as g_git
from changeintel.implement import Implementation
from changeintel.testrunner import classify, parse_reports
from changeintel.workspace import NotApproved

from .test_pipeline import make_pipeline


def fake_runner(results_by_module, drift_file=None):
    calls = []

    def run(root, module, tests=None):
        calls.append((str(root), module, tests))
        if drift_file:  # emulate a build that rewrites a tracked generated file
            f = root / drift_file
            f.write_text(f.read_text() + "\n// generated at build time\n")
        res = results_by_module.get(module, [])
        return {"summary": {"exit_code": 0, "duration_s": 0.1}, "results": res}
    run.calls = calls
    return run


def noop_agent(run, ws, prompt):
    return {"result": {"summary": "nothing", "steps_done": [], "steps_not_done": [], "tests_added": [], "notes": []},
            "meta": {"cost_usd": 0, "num_turns": 0}}


R = lambda cls, name, status="passed", fp=None, env=False, msg=None: {
    "class": cls, "name": name, "status": status, "fingerprint": fp, "environment": env, "message": msg, "time": 0}


def approved_run(indexed, tmp_path):
    store, ix, repo, _ = indexed
    p = make_pipeline(store, repo, tmp_path)
    run = p.start(7, background=False)
    return store, repo, p, run


def test_no_branch_and_no_baseline_before_approval(indexed, tmp_path):
    store, repo, p, run = approved_run(indexed, tmp_path)
    impl = Implementation(store, repo.path, tmp_path / "wt", fake_runner({}), agent=noop_agent)
    with pytest.raises(NotApproved):
        impl.start(run["id"], "user:default/x", background=False)
    assert not (tmp_path / "wt").exists()
    assert "change-intel/" not in g_git(repo.path, "branch", "--list")


def test_branch_from_analysed_commit_and_baseline_with_drift(indexed, tmp_path):
    store, repo, p, run = approved_run(indexed, tmp_path)
    p.decide(run["id"], "analysis", "approved", "user:default/reviewer", None)
    base_head = g_git(repo.path, "rev-parse", "HEAD").strip()
    results = {"inventory": [R("x.inv.ProductServiceTest", "a"), R("x.inv.ProductServiceTest", "b", "failed", "fp1")]}
    runner = fake_runner(results, drift_file="inventory/src/main/java/x/inv/Status.java")
    impl = Implementation(store, repo.path, tmp_path / "wt", runner, agent=noop_agent, indexer=Indexer(store, repo))
    out = impl.start(run["id"], "user:default/dev", background=False)
    im = out["implementation"]
    assert im["branch"].startswith("change-intel/7-pause-a-subscription-")
    assert im["base_commit"] == run["snapshot"]["commit"]
    wt = tmp_path / "wt" / run["id"]
    assert g_git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip() == im["branch"]
    # the service's base clone is untouched
    assert g_git(repo.path, "rev-parse", "HEAD").strip() == base_head
    assert g_git(repo.path, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    # baseline ran in the worktree, for every affected module, before any change
    assert {c[0] for c in runner.calls} == {str(wt)} and {c[1] for c in runner.calls} >= {"inventory", "usage"}
    b = im["baseline"]
    assert b["modules"]["inventory"]["summary"] == {"total": 2, "passed": 1, "failed": 1, "errors": 0, "skipped": 0,
                                                     "environment": 0, "exit_code": 0, "duration_s": 0.1, "build_error": None}
    # build drift recorded and undone
    assert b["build_drift"] == ["inventory/src/main/java/x/inv/Status.java"]
    assert g_git(wt, "status", "--porcelain").strip() == ""
    assert out["stages"]["branch"]["status"] == "done" and out["stages"]["baseline"]["status"] == "done"
    assert out["gates"][1]["status"] == "started" and out["gates"][1]["decided_by"] == "user:default/dev"
    msgs = [e["message"] for e in store.events(run["id"])]
    assert any(m.startswith("Branch change-intel/7-") for m in msgs)
    assert any("Baseline captured: 1/2 passing, 1 pre-existing failure" in m for m in msgs)
    # a run that is currently implementing cannot be started again
    busy = store.get_run(run["id"]); busy["state"] = "implementing"; store.save_run(busy)
    with pytest.raises(ValueError):
        impl.start(run["id"], "user:default/dev", background=False)
    # a run stopped for review can be resumed by a human, on the same branch
    busy["state"] = "needs_review"; store.save_run(busy)
    again = impl.start(run["id"], "user:default/dev2", background=False)
    assert again["implementation"]["branch"] == im["branch"]
    assert again["implementation"]["attempt_history"][0]["started_by"] == "user:default/dev"


def test_failure_classification_against_baseline():
    base = [R("T", "same", "failed", "f1"), R("T", "differs", "failed", "f2"), R("T", "was_ok"), R("T", "fixed", "failed", "f3"),
            R("T", "env")]
    cur = [R("T", "same", "failed", "f1"), R("T", "differs", "failed", "f9"), R("T", "was_ok", "error", "f4"), R("T", "fixed"),
           R("T", "env", "error", "f5", env=True), R("T", "brand_new", "failed", "f6"), R("T", "new_ok"), R("T", "sk", "skipped")]
    c = classify(base, cur)
    names = {k: [r["name"] for r in v] for k, v in c.items() if isinstance(v, list)}
    assert names["preexisting"] == ["same"] and names["changed"] == ["differs"] and names["regression"] == ["was_ok"]
    assert names["fixed"] == ["fixed"] and names["environment"] == ["env"] and names["new_test"] == ["brand_new"]
    assert c["blocking"] == 3   # regression + new failing test + changed failure; never pre-existing or environment


def test_fingerprints_ignore_volatile_details_and_detect_environment(tmp_path):
    def report(msg, frame_line):
        return textwrap.dedent(f"""\
            <testsuite><testcase classname="x.inv.ProductServiceTest" name="t" time="0.1">
              <failure message="{msg}" type="java.lang.AssertionError">java.lang.AssertionError: {msg}
            	at org.junit.Assert.fail(Assert.java:1)
            	{frame_line}
            	at x.inv.ProductServiceTest.t(ProductServiceTest.java:10)</failure></testcase></testsuite>""")
    d1, d2, d3 = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    for d in (d1, d2, d3):
        d.mkdir()
    (d1 / "TEST-1.xml").write_text(report("id 123 at 0x7ff1 not found", "at x.inv.ProductService.get(ProductService.java:5)"))
    (d2 / "TEST-1.xml").write_text(report("id 987 at 0x1ab2 not found", "at x.inv.ProductService.get(ProductService.java:9)"))
    (d3 / "TEST-1.xml").write_text(report("Could not find a valid Docker environment", "at x.inv.ProductService.get(ProductService.java:5)"))
    a, b, c = parse_reports(d1)[0], parse_reports(d2)[0], parse_reports(d3)[0]
    assert a["frame"] == "x.inv.ProductService.get"          # production frame preferred over the test frame
    assert a["fingerprint"] == b["fingerprint"]              # numbers/addresses differ, same failure
    assert c["environment"] is True and not a["environment"]


def test_agent_is_never_implicit(indexed, tmp_path):
    store, repo, *_ = approved_run(indexed, tmp_path)
    with pytest.raises(ValueError):
        Implementation(store, repo.path, tmp_path / "wt", agent=None)


def test_new_test_inheriting_a_broken_fixture_is_not_blocking():
    base = [R("T", "old1", "failed", "a", msg="Status expected:<201> but was:<500>"),
            R("T", "old2", "failed", "b", msg="Status expected:<200> but was:<500>"), R("U", "ok")]
    for r in base:
        r["failure_type"] = "java.lang.AssertionError" if r["status"] == "failed" else None
    cur = base[:2] + [R("U", "ok"),
                      {**R("T", "brand_new", "failed", "c", msg="Status expected:<200> but was:<500>"), "failure_type": "java.lang.AssertionError"},
                      {**R("U", "really_new", "failed", "d", msg="expected paused"), "failure_type": "java.lang.AssertionError"}]
    c = classify(base, cur)
    assert [r["name"] for r in c["inherited"]] == ["brand_new"]
    assert [r["name"] for r in c["new_test"]] == ["really_new"]
    assert c["blocking"] == 1
