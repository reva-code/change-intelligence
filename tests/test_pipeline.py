import json

from fastapi.testclient import TestClient

from changeintel.azure import FixtureBoards
from changeintel.llm import ScriptedLLM
from changeintel.pipeline import Pipeline, run_graph

INV = "inventory/x.inv."
TICKET = {"id": 7, "type": "User Story", "title": "Pause a subscription", "state": "New", "priority": 2,
          "tags": ["demo"], "description": "Customers can pause.", "acceptance_criteria": "- usage rejected while paused",
          "related_ids": [], "comments": [], "url": None}


def scripted():
    return ScriptedLLM({
        "requirements": lambda p: {"summary": "pause", "change_type": "feature",
                                   "requirements": [{"id": "R1", "text": "pause", "kind": "functional", "source": "title"}],
                                   "domain_mapping": [{"ticket_term": "subscription", "code_term": "Product", "rationale": "TMF637"},
                                                      {"ticket_term": "pause", "code_term": "suspended", "rationale": "state"}],
                                   "search_terms": ["Product", "Status", "suspended"], "assumptions": [], "open_questions": []},
        "scope": lambda p: {"seeds": [{"node_id": f"class:{INV}ProductService", "change": "add", "reason": "new op", "requirement_ids": ["R1"]},
                                      {"node_id": f"class:{INV}Product", "change": "schema", "reason": "resume date", "requirement_ids": ["R1"]},
                                      {"node_id": "class:inventory/x.inv.DoesNotExist", "change": "modify", "reason": "hallucinated", "requirement_ids": []}],
                            "additions": [{"id": "pause", "kind": "method", "name": "pause", "parent_node_id": f"class:{INV}ProductService",
                                           "signature": "Product pause(String id)", "reason": "R1", "requirement_ids": ["R1"],
                                           "uses_node_ids": [f"method:{INV}StatusMachine#validate(Status,Status)"]},
                                          {"id": "add:usage.checkPaused", "kind": "method", "name": "checkPaused",
                                           "parent_node_id": "class:usage/x.use.UsageService", "signature": "void checkPaused(String id)",
                                           "reason": "R1", "requirement_ids": ["R1"],
                                           "uses_node_ids": ["endpoint:inventory:GET /api/v4/product/{}", "new:add:pause", "made:up",
                                                            f"class:{INV}Status"]}],
                            "excluded": []},
        "plan": lambda p: {"approach": "a", "steps": [
            {"n": 1, "title": "add pause", "description": "d; InventoryApp needs @EnableScheduling; UsageApp stays as it is", "node_ids": [f"class:{INV}ProductService", "new:pause", "add:checkPaused", "bogus:node"],
             "files": ["inventory/src/main/java/x/inv/ProductService.java", "inventory/src/main/java/x/inv/StatusMachine.java",
                       "inventory/src/test/java/x/inv/ProductServiceTest.java", "README.md"],
             "new_files": ["inventory/src/test/java/x/inv/ProductServicePauseTest.java"], "new_endpoints": ["POST /api/v4/product/{id}/pause"], "requirement_ids": ["R1"], "depends_on": [], "verification": "v"}],
            "risks": [], "out_of_scope": [], "questions_for_reviewer": ["Where does StatusMachine live?", "Reuse suspended?"]},
        "plan_review": lambda p: {"step_updates": [{"n": 1, "description": "revised with real StatusMachine source",
                                                    "files": ["inventory/src/main/java/x/inv/StatusMachine.java", "inventory/src/main/java/x/inv/InventoryApp.java"], "new_files": []},
                                                   {"n": 99, "description": "x", "files": [], "new_files": []}],
                                  "questions_for_reviewer": ["Reuse suspended?"],
                                  "additional_risks": [{"risk": "r", "severity": "low", "mitigation": "m", "node_ids": ["nope"]}]},
        "test_plan": lambda p: {"strategy": "s", "cases": [
            {"id": "T2", "level": "unit", "title": "pause twice", "target": "new:pause", "test_class": "ProductServicePauseTest",
             "test_class_exists": False, "follows_pattern_of": "", "given": "g", "when": "w", "then": "t", "requirement_ids": ["R1"],
             "edge_case": True},
            {"id": "T1", "level": "unit", "title": "pause active", "target": "new:pause", "test_class": f"class:{INV}ProductServiceTest",
             "test_class_exists": True, "follows_pattern_of": f"method:{INV}ProductServiceTest#patch_rejectsSameStatus()",
             "given": "g", "when": "w", "then": "t", "requirement_ids": ["R1"], "edge_case": False}],
            "rerun": [f"method:{INV}ProductServiceTest#patch_rejectsSameStatus()", "method:nope"], "not_covered": []},
    })


def make_pipeline(store, repo, tmp_path, llm=None):
    fx = tmp_path / "items.json"
    fx.write_text(json.dumps([TICKET]))
    return Pipeline(store, llm or scripted(), FixtureBoards(fx), repo.path, repo.slug)


def test_pipeline_runs_to_the_approval_gate_and_validates_llm_output(indexed, tmp_path):
    store, ix, repo, _ = indexed
    p = make_pipeline(store, repo, tmp_path)
    run = p.start(7, background=False)
    assert run["state"] == "awaiting_approval", run.get("error")
    seeds = [s["node_id"] for s in run["scope"]["seeds"]]
    assert seeds[:2] == [f"class:{INV}ProductService", f"class:{INV}Product"]
    # fix 1: production code the plan edits outside the impact set becomes a seed and impact is recomputed
    plan_seeds = [s for s in run["scope"]["seeds"] if s.get("source") == "plan"]
    assert [(s["node_id"], s["reason"]) for s in plan_seeds] == [(f"class:{INV}StatusMachine", "edited by plan step 1"),
                                                                  (f"class:{INV}InventoryApp", "named in plan step 1, edit confirmed by plan review")]
    assert any(e["message"].startswith("Impact expanded") for e in store.events(run["id"]))
    # own test file is in scope; README is genuinely outside; a duplicate test class is flagged
    assert [w["file"] for w in run["plan_warnings"]] == ["README.md", "inventory/src/test/java/x/inv/ProductServicePauseTest.java"]
    assert "extend the existing ProductServiceTest" in run["plan_warnings"][1]["warning"]
    # fix 4: plan review pass after expansion
    rv = run["plan_review"]
    assert set(rv["mentioned"]) == {f"class:{INV}InventoryApp", "class:usage/x.use.UsageApp"}
    assert rv["confirmed"] == [f"class:{INV}InventoryApp"]          # named but not edited -> not a seed
    assert "class:usage/x.use.UsageApp" not in [s["node_id"] for s in run["scope"]["seeds"]]
    assert rv["steps_updated"] == [1] and rv["unknown_steps"] == [99]
    assert run["plan"]["steps"][0]["description"] == "revised with real StatusMachine source" and run["plan"]["steps"][0]["revised"]
    assert run["plan"]["questions_for_reviewer"] == ["Reuse suspended?"]
    assert run["plan"]["risks"][-1]["node_ids"] == []
    # test case aimed at a new class is moved into the existing test class of its target
    t2 = next(c for c in run["test_plan"]["cases"] if c["id"] == "T2")
    assert t2["test_class"] == f"class:{INV}ProductServiceTest" and t2["redirected_from"] == "ProductServicePauseTest"
    # missing tests carry a priority and are grouped by class
    ms = run["impact"]["tests"]["missing"]
    assert all(m["priority"] in ("P1", "P2", "P3") for m in ms)
    assert {g["name"] for g in run["impact"]["tests"]["missing_groups"]} >= {"ProductService"}
    assert "seed class:inventory/x.inv.DoesNotExist (not in graph)" in run["stages"]["scope"]["dropped"]
    step = run["plan"]["steps"][0]
    assert step["node_ids"] == [f"class:{INV}ProductService", "new:pause", "new:usage.checkPaused"]
    adds = {a["id"]: a for a in run["scope"]["additions"]}
    assert set(adds) == {"pause", "usage.checkPaused"}
    assert adds["usage.checkPaused"]["uses_node_ids"] == ["endpoint:inventory:GET /api/v4/product/{}", "pause", f"class:{INV}Status"]
    # fix 3: an internal class of another service is a boundary violation, not a dependency
    v = run["impact"]["boundary_violations"]
    assert [(x["addition"], x["target"]) for x in v] == [("usage.checkPaused", f"class:{INV}Status")]
    assert "cannot be imported" in v[0]["why"]
    assert "addition usage.checkPaused: uses made:up (not in graph)" in run["stages"]["scope"]["dropped"]
    assert run["impact"]["new_dependencies"] == [{"addition": "usage.checkPaused", "from_module": "usage",
        "target": "endpoint:inventory:GET /api/v4/product/{}", "to_module": "inventory", "kind": "endpoint"}]
    assert "new call(s) into inventory" in next(f for f in run["risk"]["factors"] if f["name"] == "Downstream services")["detail"]
    assert run["test_plan"]["rerun"] == [f"method:{INV}ProductServiceTest#patch_rejectsSameStatus()"]
    assert run["risk"]["level"] in ("LOW", "MEDIUM", "HIGH")
    plan_prompt = next(pr for st, pr in p.llm.calls if st == "plan")
    assert "VERIFIED MODULE FACTS" in plan_prompt and '"scheduling_enabled": false' in plan_prompt
    assert run["module_facts"]["boundary_violations"] == v
    types = [e["type"] for e in store.events(run["id"])]
    assert types[0] == "ticket" and types[-1] == "gate"

    viz = run_graph(store.load_graph(), run)
    by_id = {n["id"]: n for n in viz["nodes"]}
    assert by_id["ticket:7"]["status"] == "ticket"
    assert by_id[f"class:{INV}ProductService"]["status"] == "modified"
    assert by_id["new:pause"]["status"] == "new" and by_id["new:pause"]["stage"] == "plan"
    assert any(e["kind"] == "AFFECTS" and e["source"] == "ticket:7" for e in viz["edges"])
    assert any(e["kind"] == "HTTP_CALLS" and e.get("planned") and e["source"] == "new:usage.checkPaused" for e in viz["edges"])

    with __import__("pytest").raises(ValueError):
        p.decide(run["id"], "implementation", "approved", "user:default/x", None)
    done = p.decide(run["id"], "analysis", "approved", "user:default/reviewer", "looks right")
    assert done["state"] == "approved" and done["gates"][0]["decided_by"] == "user:default/reviewer"
    assert store.approvals(run["id"])[0]["decision"] == "approved"


def test_llm_failure_marks_the_run_failed_with_the_stage(indexed, tmp_path):
    store, ix, repo, _ = indexed
    llm = scripted()
    del llm.handlers["plan"]
    run = make_pipeline(store, repo, tmp_path, llm).start(7, background=False)
    assert run["state"] == "failed" and run["error"]["stage"] == "plan"
    assert run["stages"]["impact"]["status"] == "done"


def test_api_end_to_end(indexed, tmp_path, monkeypatch):
    from changeintel.api import Context, Settings, create_app
    store, ix, repo, _ = indexed
    fx = tmp_path / "items.json"
    fx.write_text(json.dumps([TICKET]))
    monkeypatch.setenv("CI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CI_REPO_URL", "https://github.com/example/mini-engine")
    monkeypatch.setenv("CI_SERVICE_TOKEN", "s3cret")
    ctx = Context(Settings(), llm=scripted(), boards=FixtureBoards(fx))
    ctx.store, ctx.indexer = store, ix
    ctx.pipeline = make_pipeline(store, repo, tmp_path)
    client = TestClient(create_app(ctx))
    assert client.get("/repo").status_code == 401
    h = {"x-ci-token": "s3cret"}
    repo_view = client.get("/repo", headers=h).json()
    assert {m["name"] for m in repo_view["modules"]} >= {"inventory", "usage", "legacy"}
    assert next(m for m in repo_view["modules"] if m["name"] == "legacy")["attrs"]["status"] == "missing"
    hits = client.get("/graph/search", params={"q": "StatusMachine"}, headers=h).json()
    assert hits[0]["name"] == "StatusMachine"
    node = client.get("/graph/node", params={"id": f"class:{INV}ProductService"}, headers=h).json()
    assert "INJECTS" in node["incoming"] and node["url"].startswith("https://github.com/example/mini-engine/blob/")
    imp = client.post("/impact", json={"seeds": [{"node_id": f"class:{INV}Product", "change": "schema"}]}, headers=h).json()
    assert imp["impact"]["counts"]["cross_service"] == 1 and imp["graph"]["nodes"]
    run = client.post("/tickets/7/runs", headers=h).json()
    rid = run["id"]
    ctx.pipeline._threads[rid].join(timeout=30)
    assert client.get(f"/runs/{rid}", headers=h).json()["state"] == "awaiting_approval"
    assert client.get(f"/runs/{rid}/events", params={"after": 0}, headers=h).json()
    bad = client.post(f"/runs/{rid}/decision", json={"decision": "maybe"}, headers=h)
    assert bad.status_code == 400
    ok = client.post(f"/runs/{rid}/decision", json={"decision": "approved", "actor": "user:default/r"}, headers=h).json()
    assert ok["state"] == "approved"


def test_requirements_and_scope_are_reused_for_identical_input(indexed, tmp_path):
    store, ix, repo, _ = indexed
    llm = scripted()
    p = make_pipeline(store, repo, tmp_path, llm)
    first = p.start(7, background=False)
    second = p.start(7, background=False)
    stages_called = [s for s, _ in llm.calls]
    assert stages_called.count("requirements") == 1 and stages_called.count("scope") == 1
    assert stages_called.count("plan") == 2 and stages_called.count("test_plan") == 2   # always fresh
    meta = second["stages"]["scope"]["meta"]
    assert meta["cached"] is True and meta["from_run"] == first["id"]
    assert second["scope"]["seeds"] == first["scope"]["seeds"]
    assert any(e["message"].startswith("(reused") for e in store.events(second["id"]))
    p.start(7, background=False, fresh=True)
    assert [s for s, _ in llm.calls].count("requirements") == 2


def test_claude_cli_uses_the_fast_model_for_light_stages(monkeypatch):
    from changeintel.llm import ClaudeCLI
    monkeypatch.delenv("CI_LLM_MODEL", raising=False)
    monkeypatch.delenv("CI_LLM_FAST_MODEL", raising=False)
    c = ClaudeCLI()
    assert c.model_for("requirements") == "haiku" and c.model_for("plan_review") == "haiku"
    assert c.model_for("scope") == "sonnet" and c.model_for("plan") == "sonnet" and c.model_for("test_plan") == "haiku"


def test_run_budget_stops_before_overspending(indexed, tmp_path):
    store, ix, repo, _ = indexed
    llm = scripted()
    orig = llm.structured
    llm.structured = lambda st, sy, pr, sc: (orig(st, sy, pr, sc)[0], {"model": "scripted", "cost_usd": 0.35, "duration_s": 0})
    run = make_pipeline(store, repo, tmp_path, llm).start(7, background=False)
    assert run["state"] == "failed" and "budget" in run["error"]["message"]
    assert run["llm_cost_usd"] <= 0.8
