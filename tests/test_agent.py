from changeintel.indexer import Indexer
from changeintel.agent_tools import Tools
from changeintel.github import git as g_git
from changeintel.implement import Implementation
from changeintel.scope import choose_slice

from .test_implement import R, approved_run, fake_runner

SVC = "inventory/src/main/java/x/inv/ProductService.java"


def test_slice_keeps_one_service_and_defers_the_rest():
    run = {"plan": {"steps": [
        {"n": 1, "title": "a", "files": ["inventory/src/main/java/A.java"], "new_files": []},
        {"n": 2, "title": "b", "files": ["README.md"], "new_files": ["inventory/src/test/java/BTest.java"]},
        {"n": 3, "title": "c", "files": ["usage/src/main/java/C.java"], "new_files": []},
        {"n": 4, "title": "d", "files": ["inventory/src/main/java/D.java", "usage/src/main/java/E.java"], "new_files": []}]}}
    sl = choose_slice(run)
    assert sl["module"] == "inventory" and sl["steps"] == [1, 2] and sl["deferred_steps"] == [3, 4]
    assert sl["planned_files"] == ["inventory/src/main/java/A.java", "inventory/src/test/java/BTest.java"]


def test_agent_works_only_through_scope_checked_tools(indexed, tmp_path):
    seen = {}
    store, repo, p, run = approved_run(indexed, tmp_path)
    p.decide(run["id"], "analysis", "approved", "user:default/reviewer", None)
    runner = fake_runner({"inventory": [R("x.inv.ProductServiceTest", "patch_rejectsSameStatus", "failed", "fp-old")]})

    def scripted_agent(run, ws, prompt):
        t = Tools(store, run["id"], runner=runner, compiler=lambda root, m: (0, ""))
        seen["prompt"] = prompt
        seen["read"] = t.read_file(SVC)
        seen["escape"] = t.read_file("../../../etc/passwd")
        seen["ok"] = t.apply_patch(SVC, "public void untestedHelper",
                                   "public Product pause(String id) { return get(id); }\n    public void untestedHelper")
        seen["twice"] = t.apply_patch(SVC, "return", "return")
        seen["other_service"] = t.apply_patch("usage/src/main/java/x/use/UsageService.java", "public void record", "void record")
        seen["ci"] = t.apply_patch(".github/workflows/ci.yml", "name: CI", "name: X")
        seen["boundary"] = t.apply_patch("inventory/src/main/java/x/inv/Notify.java", "",
                                         "package x.inv;\nimport x.use.UsageService;\nclass Notify {}\n")
        seen["migration"] = t.apply_patch("inventory/src/main/resources/db/migration/V2__pause.sql", "",
                                          "alter table product add x int;")
        seen["test"] = t.apply_patch("inventory/src/test/java/x/inv/ProductServiceTest.java",
                                     "@Test void patch_rejectsSameStatus()",
                                     "@Test void pause_works() {}\n    @Test void patch_rejectsSameStatus()")
        seen["compile"] = t.compile()
        seen["tests"] = t.run_tests(["ProductServiceTest"])
        seen["diff"] = t.git_diff()
        return {"result": {"summary": "done", "steps_done": [1], "steps_not_done": [], "tests_added": ["pause_works"],
                           "notes": []}, "meta": {"cost_usd": 0.12, "num_turns": 9}}

    impl = Implementation(store, repo.path, tmp_path / "wt", runner, agent=scripted_agent, indexer=Indexer(store, repo))
    impl.compiler = lambda root, m: (0, "")
    out = impl.start(run["id"], "user:default/dev", background=False)

    assert '"service": "inventory"' in seen["prompt"] and "pre_existing_failures_do_not_fix" in seen["prompt"]
    assert "ProductService" in seen["read"] and seen["escape"].startswith("ERROR")
    assert seen["ok"].startswith("OK: updated") and "flagged" not in seen["ok"]
    assert seen["twice"].startswith("ERROR: old_text occurs")
    assert seen["other_service"].startswith("BLOCKED") and "outside the service" in seen["other_service"]
    assert seen["ci"].startswith("BLOCKED")
    assert seen["boundary"].startswith("BLOCKED") and "service-boundary" in seen["boundary"]
    assert "flagged" in seen["migration"] and "database change" in seen["migration"]
    assert seen["test"].startswith("OK") and "flagged" not in seen["test"]
    assert seen["compile"] == "BUILD OK"
    assert "pre-existing failures 1" in seen["tests"] and "new failures 0" in seen["tests"]
    assert "pause(String id)" in seen["diff"]

    wt = tmp_path / "wt" / run["id"]
    assert not (wt / "inventory/src/main/java/x/inv/Notify.java").exists()       # blocked writes never happen
    assert "public void record" in (wt / "usage/src/main/java/x/use/UsageService.java").read_text()

    im = out["implementation"]
    assert im["slice"]["module"] == "inventory"
    assert sorted(im["scope_audit"]["files"]) == [SVC, "inventory/src/main/resources/db/migration/V2__pause.sql",
                                                  "inventory/src/test/java/x/inv/ProductServiceTest.java"]
    assert [(f["path"].split("/")[-1], f["decision"]) for f in im["scope_audit"]["findings"]] == [("V2__pause.sql", "flag")]
    assert im["cost_usd"] == 0.12
    tools = [e for e in store.events(run["id"]) if e["type"] == "tool"]
    assert {e["data"]["tool"] for e in tools} == {"read_file", "apply_patch", "compile", "run_tests", "git_diff"}
    assert any(e["data"].get("decision") == "block" for e in tools)
    assert g_git(repo.path, "status", "--porcelain").strip() == ""              # base clone untouched


def _impl_with(indexed, tmp_path, rounds, agent_cost=0.1, compile_results=None):
    """Runner returns `rounds[i]` on the i-th full-suite call (targeted calls get the same results)."""
    store, repo, p, run = approved_run(indexed, tmp_path)
    p.decide(run["id"], "analysis", "approved", "user:default/reviewer", None)
    base = [R("x.inv.ProductServiceTest", "old_fail", "failed", "fp-old"), R("x.inv.ProductServiceTest", "ok")]
    state = {"full": 0, "agent": 0}

    def runner(root, module, tests=None):
        if state["full"] == 0 and tests is None and state["agent"] == 0:
            res = base                                    # baseline (before the agent ran)
        else:
            res = rounds[min(state["full"], len(rounds) - 1)]
            if tests is None:
                state["full"] += 1
        return {"summary": {"exit_code": 0}, "results": res if module == "inventory" else []}

    def agent(run, ws, prompt, repair=False):
        state["agent"] += 1
        if not repair:
            (ws.path / SVC).write_text((ws.path / SVC).read_text() + "\n// pause\n")
        return {"result": {"summary": "fixed" if repair else "implemented", "steps_done": [1], "steps_not_done": [],
                           "tests_added": [], "notes": []}, "meta": {"cost_usd": agent_cost, "num_turns": 3}}

    impl = Implementation(store, repo.path, tmp_path / "wt", runner, agent=agent, indexer=Indexer(store, repo))
    compiles = iter(compile_results or [])
    impl.compiler = lambda root, m: next(compiles, (0, ""))
    return store, impl, impl.start(run["id"], "user:default/dev", background=False), state


OLD = R("x.inv.ProductServiceTest", "old_fail", "failed", "fp-old")


def test_preexisting_failures_are_not_blamed_and_need_no_repair(indexed, tmp_path):
    store, impl, out, state = _impl_with(indexed, tmp_path, [[OLD, R("x.inv.ProductServiceTest", "ok")]])
    v = out["implementation"]["verdict"]
    assert v["ok"] is True and state["agent"] == 1 and "repairs" not in out["implementation"]
    rnd = out["implementation"]["test_rounds"][-1]
    assert rnd["counts"]["preexisting"] == 1 and rnd["blocking"] == 0
    assert out["implementation"]["stopped_at"] == "verified"


def test_regression_is_repaired_then_verified(indexed, tmp_path):
    broken = [OLD, R("x.inv.ProductServiceTest", "ok", "failed", "fp-new", msg="expected 200 but was 500")]
    fixed = [OLD, R("x.inv.ProductServiceTest", "ok")]
    store, impl, out, state = _impl_with(indexed, tmp_path, [broken, fixed])
    im = out["implementation"]
    assert [r["blocking"] for r in im["test_rounds"]] == [1, 0]
    assert im["test_rounds"][0]["failures"][0]["kind"] == "regression"
    assert len(im["repairs"]) == 1 and im["verdict"]["ok"] is True
    assert im["cost_usd"] == 0.2
    msgs = [e["message"] for e in store.events(out["id"])]
    assert any(m.startswith("Repair attempt 1/2") for m in msgs)


def test_unfixable_regression_stops_for_human_review_after_max_repairs(indexed, tmp_path):
    broken = [OLD, R("x.inv.ProductServiceTest", "ok", "failed", "fp-new")]
    store, impl, out, state = _impl_with(indexed, tmp_path, [broken])
    im = out["implementation"]
    assert out["state"] == "needs_review" and im["stopped_at"] == "testing"
    assert len(im["repairs"]) == 2 and state["agent"] == 3
    assert "1 new test failure" in im["verdict"]["reason"]


def test_repairs_stop_at_the_phase2_budget(indexed, tmp_path):
    broken = [OLD, R("x.inv.ProductServiceTest", "ok", "failed", "fp-new")]
    store, impl, out, state = _impl_with(indexed, tmp_path, [broken], agent_cost=1.5)
    im = out["implementation"]
    assert "repairs" not in im and state["agent"] == 1
    assert "budget" in im["verdict"]["reason"] and out["state"] == "needs_review"


def test_compile_failure_triggers_repair(indexed, tmp_path):
    ok = [OLD, R("x.inv.ProductServiceTest", "ok")]
    store, impl, out, state = _impl_with(indexed, tmp_path, [ok], compile_results=[(1, "[ERROR] /x/ProductService.java:[3,5] cannot find symbol")])
    im = out["implementation"]
    assert im["test_rounds"][0]["compile"] is False and im["test_rounds"][-1]["compile"] is True
    assert len(im["repairs"]) == 1 and im["verdict"]["ok"] is True


def test_planned_vs_actual_from_the_branch_graph(indexed, tmp_path):
    ok = [OLD, R("x.inv.ProductServiceTest", "ok")]
    store, impl, out, state = _impl_with(indexed, tmp_path, [ok])
    im = out["implementation"]
    pva = im["planned_vs_actual"]
    # the fake agent appended a comment to ProductService.java only
    assert im["actual"]["files"] == [SVC]
    assert pva["actual"]["files"] == 1 and pva["actual"]["classes"] >= 1
    assert pva["expected"]["files"] == len(im["slice"]["planned_files"])
    assert {u["file"] for u in pva["unexpected"]} == set()          # ProductService.java was planned
    assert any(n.get("explanation") == "planned but not changed" for n in pva["not_done"])
    assert out["stages"]["graph_update"]["status"] == "done"
    assert any(e["message"].startswith("Planned vs actual: expected") for e in store.events(out["id"]))


def test_branch_graph_sees_real_new_code(indexed, tmp_path):
    store, repo, p, run = approved_run(indexed, tmp_path)
    p.decide(run["id"], "analysis", "approved", "user:default/reviewer", None)

    def agent(run, ws, prompt, repair=False):
        f = ws.path / "inventory/src/main/java/x/inv/ProductController.java"
        f.write_text(f.read_text().replace("    @PatchMapping", "    @PostMapping(\"/product/{id}/pause\")\n"
                                           "    public Product pause(@PathVariable String id) { return service.get(id); }\n    @PatchMapping"))
        t = ws.path / "inventory/src/test/java/x/inv/ProductServiceTest.java"
        t.write_text(t.read_text().replace("    @Test void patch_rejectsSameStatus()", "    @Test void pause_works() {}\n    @Test void patch_rejectsSameStatus()"))
        return {"result": {"summary": "s", "steps_done": [1], "steps_not_done": [], "tests_added": [], "notes": []},
                "meta": {"cost_usd": 0.1}}

    runner = fake_runner({"inventory": [OLD]})
    impl = Implementation(store, repo.path, tmp_path / "wt", runner, agent=agent, indexer=Indexer(store, repo))
    impl.compiler = lambda root, m: (0, "")
    im = impl.start(run["id"], "user:default/dev", background=False)["implementation"]
    assert im["actual"]["endpoints_added"] == ["endpoint:inventory:POST /api/v4/product/{}/pause"]
    assert im["actual"]["tests_added"] == ["method:inventory/x.inv.ProductServiceTest#pause_works()"]
    unexpected = {u["file"]: u for u in im["planned_vs_actual"]["unexpected"]}
    assert unexpected["inventory/src/main/java/x/inv/ProductController.java"]["review"] is True
    assert "inventory/src/test/java/x/inv/ProductServiceTest.java" not in unexpected   # planned in step 1


class FakePublisher:
    def __init__(self):
        self.calls = []

    def commit(self, ws, files, message):
        from changeintel.github import git
        git(ws.path, "add", "--", *files)
        git(ws.path, "commit", "-q", "-m", message)
        self.calls.append(("commit", files, message))
        return git(ws.path, "rev-parse", "HEAD").strip()

    def push(self, ws):
        self.calls.append(("push", ws.branch))

    def open_pr(self, ws, title, body):
        self.calls.append(("pr", title, body))
        return {"url": "https://github.com/example/mini-engine/pull/5", "number": 5}


class FakeBoards:
    def __init__(self):
        self.comments = []

    def comment(self, item_id, text_html):
        self.comments.append((item_id, text_html))
        return {"id": 1}


def _verified(indexed, tmp_path, rounds):
    store, impl, out, state = _impl_with(indexed, tmp_path, rounds)
    impl.publisher, impl.boards = FakePublisher(), FakeBoards()
    return store, impl, out


def test_pr_and_work_item_update_after_verification(indexed, tmp_path):
    store, impl, out = _verified(indexed, tmp_path, [[OLD, R("x.inv.ProductServiceTest", "ok")]])
    assert out["state"] == "ready_for_pr"                      # waits for a human by default
    assert impl.publisher.calls == []
    done = impl.create_pr(out["id"], "user:default/dev")
    im = done["implementation"]
    assert done["state"] == "pr_created" and im["pr"]["number"] == 5 and im["pr"]["created_by"] == "user:default/dev"
    kinds = [c[0] for c in impl.publisher.calls]
    assert kinds == ["commit", "push", "pr"]
    commit_files, message = impl.publisher.calls[0][1], impl.publisher.calls[0][2]
    assert commit_files == [SVC]                                # build drift never committed
    assert "AB#7" in message and "Claude" not in message and "Co-Authored-By" not in message
    title, body = impl.publisher.calls[2][1], impl.publisher.calls[2][2]
    assert title.endswith("(AB#7)")
    for section in ("## Tests", "pre-existing failures", "## Planned vs actual", "## Risk", "Deferred" if im["slice"]["deferred"] else "## Summary"):
        assert section in body
    assert "Claude" not in body
    (item, html_), = impl.boards.comments
    assert item == 7 and "pull/5" in html_ and "Risk:" in html_ and "Planned vs actual" in html_
    assert done["stages"]["ticket_update"]["status"] == "done"
    import pytest
    with pytest.raises(ValueError):
        impl.create_pr(out["id"], "user:default/dev")         # only once


def test_no_pr_with_unresolved_regressions(indexed, tmp_path):
    import pytest
    store, impl, out = _verified(indexed, tmp_path, [[OLD, R("x.inv.ProductServiceTest", "ok", "failed", "fp-new")]])
    assert out["state"] == "needs_review"
    with pytest.raises(ValueError):
        impl.create_pr(out["id"], "user:default/dev")
    assert impl.publisher.calls == []


def test_ticket_update_failure_does_not_undo_the_pr(indexed, tmp_path):
    store, impl, out = _verified(indexed, tmp_path, [[OLD, R("x.inv.ProductServiceTest", "ok")]])

    class Down:
        def comment(self, *a):
            raise RuntimeError("Azure DevOps rejected the credentials (HTTP 401).")
    impl.boards = Down()
    done = impl.create_pr(out["id"], "user:default/dev")
    assert done["state"] == "pr_created" and done["stages"]["ticket_update"]["status"] == "failed"
    assert any("Could not update work item" in e["message"] for e in store.events(out["id"]))


def test_scope_guard_names_the_service_behind_a_new_url():
    from changeintel.scope import ScopeGuard
    from changeintel.store import Graph, Node
    g = Graph()
    for name, port, st in (("inv", 8084, "built"), ("comm", 8088, "built"), ("legacy", 8085, "disabled")):
        g.add_node(Node(id=f"module:{name}", kind="module", name=name, attrs={"port": port, "status": st}))
    run = {"implementation": {"slice": {"module": "inv", "planned_files": ["inv/src/main/resources/application.yml"]},
                              "baseline": {"build_drift": []}},
           "impact": {"new_dependencies": [{"to_module": "comm"}]}}
    guard = ScopeGuard(g, run)
    wrong = guard.check("inv/src/main/resources/application.yml", "a: 1\n", "a: 1\ncomm:\n  url: http://localhost:8085\n")
    assert wrong["decision"] == "flag"
    assert any("points to legacy (disabled), not the planned comm (port 8088)" in r for r in wrong["reasons"])
    right = guard.check("inv/src/main/resources/application.yml", "a: 1\n", "a: 1\ncomm:\n  url: http://localhost:8088\n")
    assert not any("not the planned" in r for r in right["reasons"])
    nobody = guard.check("inv/src/main/resources/application.yml", "a: 1\n", "a: 1\nx: http://localhost:9999\n")
    assert any("no service in this repository listens on port 9999" in r for r in nobody["reasons"])


def test_reviewer_follow_up_finishes_remaining_work_then_waits_for_pr(indexed, tmp_path):
    import pytest
    ok = [OLD, R("x.inv.ProductServiceTest", "ok")]
    store, impl, out, state = _impl_with(indexed, tmp_path, [ok])
    assert out["state"] == "ready_for_pr"
    with pytest.raises(ValueError):
        impl.continue_work(out["id"], "user:default/rev", "", background=False)
    done = impl.continue_work(out["id"], "user:default/rev", "Finish step 1; use port 8088", background=False)
    im = done["implementation"]
    assert done["state"] == "ready_for_pr" and im["followups"][0]["by"] == "user:default/rev"
    assert im["repairs"][-1]["trigger"]["reviewer_instructions"] == "Finish step 1; use port 8088"
    assert im["test_rounds"][-1]["label"] == "after follow-up"
    msgs = [e["message"] for e in store.events(out["id"])]
    assert any(m.startswith("Follow-up requested by user:default/rev") for m in msgs)


def test_publication_resumes_after_a_failed_pr_call(indexed, tmp_path):
    import pytest
    store, impl, out = _verified(indexed, tmp_path, [[OLD, R("x.inv.ProductServiceTest", "ok")]])
    flaky = impl.publisher
    real_open = flaky.open_pr
    calls = {"n": 0}

    def open_pr(ws, title, body):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("gh pr create failed: GraphQL: Something went wrong")
        return real_open(ws, title, body)
    flaky.open_pr = open_pr
    with pytest.raises(RuntimeError):
        impl.create_pr(out["id"], "user:default/dev")
    mid = store.get_run(out["id"])
    assert mid["state"] == "needs_review" and mid["implementation"]["commit"] and "pr" not in mid["implementation"]
    done = impl.create_pr(out["id"], "user:default/dev")
    assert done["state"] == "pr_created" and done["implementation"]["pr"]["number"] == 5
    assert [c[0] for c in flaky.calls].count("commit") == 1          # no second commit
    assert any("already exists" in e["message"] for e in store.events(out["id"]))


def test_recheck_without_ai_and_prompt_names_broken_test_classes(indexed, tmp_path):
    broken = [OLD, R("x.inv.ProductServiceTest", "ok", "failed", "fp-new")]
    store, impl, out, state = _impl_with(indexed, tmp_path, [broken])
    assert out["state"] == "needs_review"
    calls_before = state["agent"]
    impl.runner = fake_runner({"inventory": [OLD, R("x.inv.ProductServiceTest", "ok")]})
    done = impl.recheck(out["id"], "user:default/rev")
    assert done["state"] == "ready_for_pr" and state["agent"] == calls_before        # no AI used
    assert done["implementation"]["test_rounds"][-1]["label"] == "re-check"
    run = store.get_run(out["id"])
    prompt = impl.agent_prompt(run, run["implementation"]["slice"], [])
    assert '"ProductServiceTest": "1 of 2 tests already failing"' in prompt


def test_sdk_implementation_agent_hooks_and_resumed_repair(indexed, tmp_path):
    from changeintel.agentic.runner import ScriptedRunner
    store, repo, p, run = approved_run(indexed, tmp_path)
    p.decide(run["id"], "analysis", "approved", "user:default/reviewer", None)
    seen = {}

    def implement(spec, call):
        seen["impl_spec"] = spec
        seen["blocked"] = call("apply_patch", {"path": "usage/src/main/java/x/use/UsageService.java",
                                               "old_text": "public void record", "new_text": "void record"})
        seen["ok"] = call("apply_patch", {"path": SVC, "old_text": "public void untestedHelper",
                                          "new_text": "public Product pause(String id) { return get(id); }\n    public void untestedHelper"})
        seen["compile"] = call("compile")
        return "Implemented step 1.", 0.2

    def repair(spec, call):
        seen["repair_spec"] = spec
        return "Fixed the failing test.", 0.05

    def code_review(spec, call):
        seen.setdefault("review_specs", []).append(spec)
        seen["review_write"] = call("apply_patch", {"path": SVC, "old_text": "x", "new_text": "y"})
        seen["review_diff"] = call("git_diff")
        call("record_code_review", {"verdict": "APPROVED", "issues": []})
        return "Approved.", 0.03

    agent_runner = ScriptedRunner({"implementation": implement, "repair": repair, "code_review": code_review})
    rounds = [[OLD, R("x.inv.ProductServiceTest", "ok", "failed", "fp-new")], [OLD, R("x.inv.ProductServiceTest", "ok")]]
    state = {"n": 0}

    def runner(root, module, tests=None):
        if state["n"] == 0:
            state["n"] += 1
            return {"summary": {"exit_code": 0}, "results": [OLD, R("x.inv.ProductServiceTest", "ok")] if module == "inventory" else []}
        res = rounds[0] if state["n"] < 3 else rounds[1]
        if tests is None:
            state["n"] += 1
        return {"summary": {"exit_code": 0}, "results": res if module == "inventory" else []}

    impl = Implementation(store, repo.path, tmp_path / "wt", runner, agent="claude", indexer=Indexer(store, repo),
                          agent_runner=agent_runner)
    impl.compiler = lambda root, m: (0, "")
    out = impl.start(run["id"], "user:default/dev", background=False)
    assert seen["blocked"]["denied"].startswith("BLOCKED by the scope guard")      # denied by the hook, never ran
    assert "public void record" in (tmp_path / "wt" / run["id"] / "usage/src/main/java/x/use/UsageService.java").read_text()
    assert seen["ok"].startswith("OK: updated") and seen["compile"] == "BUILD OK"
    assert seen["impl_spec"].model == "sonnet" and "implement-approved-plan" in seen["impl_spec"].skills
    assert seen["repair_spec"].resume == "scripted-implementation-1"                # repair continues the same session
    im = out["implementation"]
    assert im["agent"]["result"]["summary"] == "Implemented step 1."
    assert im["cost_usd"] == 0.28 and im["verdict"]["ok"] is True and out["state"] == "ready_for_pr"
    rs = seen["review_specs"][0]
    assert rs.model == "sonnet" and "review-code" in rs.skills and "apply_patch" not in rs.tool_names
    assert seen["review_write"]["denied"]                                          # reviewers never change code
    assert "pause(String id)" in seen["review_diff"]                                # reviews the real diff
    assert im["code_reviews"][0]["verdict"] == "APPROVED" and out["artifacts"]["code-review"]["status"] == "approved"
    assert out["artifacts"]["test-report"]["status"] == "approved"


def test_code_review_rejection_sends_the_coder_back_then_approves(indexed, tmp_path):
    verdicts = iter([{"verdict": "REJECTED", "issues": [{"contract_id": "C2", "file": SVC, "issue": "limit not configurable"}]},
                     {"verdict": "APPROVED", "issues": []}])
    ok_rounds = [[OLD, R("x.inv.ProductServiceTest", "ok")]]
    store, impl, out, state = _impl_with(indexed, tmp_path, ok_rounds)          # run once to set up a branch
    run = store.get_run(out["id"]); run["state"] = "approved"; run["implementation"].pop("code_reviews", None)
    store.save_run(run)
    impl.code_reviewer = lambda run, ws, prompt: {"verdict": next(verdicts), "meta": {"cost_usd": 0.02}}
    again = impl.start(out["id"], "user:default/dev", background=False)
    im = again["implementation"]
    assert [r["verdict"] for r in im["code_reviews"]] == ["REJECTED", "APPROVED"]
    assert im["repairs"][-1]["trigger"]["review_issues"][0]["contract_id"] == "C2"   # coder got the issues
    assert again["artifacts"]["code-review"]["status"] == "approved"
    assert "Round 1: REJECTED" in again["artifacts"]["code-review"]["content"]
