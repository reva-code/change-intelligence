"""Phase 1 with the agent: a scripted 'brain' drives the real tools through the real PreToolUse hook."""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from changeintel.agentic.agents import AgentFileError, analysis_agents, load_agent
from changeintel.agentic.runner import PROJECT_ROOT, ScriptedRunner, SdkRunner
from changeintel.azure import FixtureBoards
from changeintel.pipeline import Pipeline, run_graph

INV = "inventory/x.inv."
TICKET = {"id": 7, "type": "User Story", "title": "Pause a subscription", "state": "New", "priority": 2,
          "tags": ["demo"], "description": "Customers can pause.", "acceptance_criteria": "- usage rejected while paused",
          "related_ids": [], "comments": [], "url": None}

REQUIREMENTS = {"summary": "pause", "change_type": "feature",
                "requirements": [{"id": "R1", "text": "pause", "kind": "functional", "source": "title"}],
                "domain_mapping": [{"ticket_term": "subscription", "code_term": "Product", "rationale": "TMF637"},
                                   {"ticket_term": "pause", "code_term": "suspended", "rationale": "state"}],
                "search_terms": ["Product", "Status", "suspended"], "assumptions": [], "open_questions": []}
SCOPE = {"seeds": [{"node_id": f"class:{INV}ProductService", "change": "add", "reason": "new op", "requirement_ids": ["R1"]},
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
         "excluded": []}


def plan(files, description="d", new_files=None):
    return {"approach": "a", "steps": [
        {"n": 1, "title": "add pause", "description": description,
         "node_ids": [f"class:{INV}ProductService", "new:pause", "add:checkPaused", "bogus:node"], "files": files,
         "new_files": new_files or [], "new_endpoints": ["POST /api/v4/product/{id}/pause"], "requirement_ids": ["R1"],
         "depends_on": [], "verification": "v"}],
        "risks": [], "out_of_scope": [], "questions_for_reviewer": ["Reuse suspended?"]}


TESTPLAN = {"strategy": "s", "cases": [
    {"id": "T2", "level": "unit", "title": "pause twice", "target": "new:pause", "test_class": "ProductServicePauseTest",
     "test_class_exists": False, "follows_pattern_of": "", "given": "g", "when": "w", "then": "t", "requirement_ids": ["R1"],
     "edge_case": True},
    {"id": "T1", "level": "unit", "title": "pause active", "target": "new:pause", "test_class": f"class:{INV}ProductServiceTest",
     "test_class_exists": True, "follows_pattern_of": f"method:{INV}ProductServiceTest#patch_rejectsSameStatus()",
     "given": "g", "when": "w", "then": "t", "requirement_ids": ["R1"], "edge_case": False}],
    "rerun": [f"method:{INV}ProductServiceTest#patch_rejectsSameStatus()", "method:nope"], "not_covered": []}


def happy_script(spec, call):
    """What the orchestrator + subagents do, as tool calls."""
    out = {}
    out["ticket"] = json.loads(call("get_ticket"))
    call("glossary")
    out["search"] = json.loads(call("search_graph", {"query": "Product Status suspended"}))
    out["write_in_analysis"] = call("apply_patch", {"path": "x", "old_text": "", "new_text": "y"})
    out["bash"] = spec.pre_hook and __import__("asyncio").run(spec.pre_hook({"tool_name": "Bash", "tool_input": {}}, None, None))
    out["validate"] = json.loads(call("validate_ticket", {"verdict": "clear", "questions": [], "assumptions": ["usage service checks status"]}))
    call("record_requirements", REQUIREMENTS)
    out["review_spec_1"] = json.loads(call("record_review", {"document": "functional-spec", "verdict": "REJECTED",
                                                            "issues": ["C1: error behaviour missing"]}))
    call("record_requirements", REQUIREMENTS)            # analyst fixes and re-records
    out["review_spec_2"] = json.loads(call("record_review", {"document": "functional-spec", "verdict": "APPROVED", "issues": []}))
    out["review_spec_3"] = call("record_review", {"document": "functional-spec", "verdict": "APPROVED", "issues": []})
    out["scope"] = json.loads(call("record_scope", SCOPE))
    out["plan1"] = json.loads(call("record_plan", plan(
        ["inventory/src/main/java/x/inv/ProductService.java", "inventory/src/main/java/x/inv/StatusMachine.java",
         "inventory/src/test/java/x/inv/ProductServiceTest.java", "README.md"],
        description="InventoryApp needs @EnableScheduling",
        new_files=["inventory/src/test/java/x/inv/ProductServicePauseTest.java"])))
    # the agent reads the result and re-records, adding the named class it really edits
    out["plan2"] = json.loads(call("record_plan", plan(
        ["inventory/src/main/java/x/inv/ProductService.java", "inventory/src/main/java/x/inv/StatusMachine.java",
         "inventory/src/test/java/x/inv/ProductServiceTest.java", "inventory/src/main/java/x/inv/InventoryApp.java",
         "README.md"], description="InventoryApp needs @EnableScheduling")))
    out["early_finish"] = call("finish_analysis", {"summary": "too early"})
    call("record_review", {"document": "technical-design", "verdict": "APPROVED", "issues": []})
    out["intel"] = json.loads(call("test_intelligence"))
    call("record_test_plan", TESTPLAN)
    out["doc"] = json.loads(call("read_artifact", {"name": "test-strategy"}))
    call("record_review", {"document": "test-strategy", "verdict": "APPROVED", "issues": []})
    out["finish"] = json.loads(call("finish_analysis", {"summary": "Adds pause; usage-service checks status."}))
    happy_script.out = out
    return "done", 0.42


def make_pipeline(store, repo, tmp_path, scripts=None):
    fx = tmp_path / "items.json"
    fx.write_text(json.dumps([TICKET]))
    runner = ScriptedRunner(scripts or {"analysis": happy_script})
    p = Pipeline(store, runner, FixtureBoards(fx), repo.path, repo.slug)
    return p


def test_agent_analysis_records_everything_and_stops_at_the_gate(indexed, tmp_path):
    store, ix, repo, _ = indexed
    p = make_pipeline(store, repo, tmp_path)
    run = p.start(7, background=False)
    o = happy_script.out
    assert run["state"] == "awaiting_approval", run.get("error")
    assert run["engine"] == "agent" and run["llm_cost_usd"] == 0.42
    # tools see the ticket and the graph
    assert o["ticket"]["title"] == "Pause a subscription" and o["search"]
    # BMAD: validation, documents, adversarial reviews (max 2 rounds), finish only after all reviews
    assert o["validate"]["status"] == "validated"
    assert o["review_spec_1"]["status"] == "rejected" and o["review_spec_2"]["status"] == "approved"
    assert o["review_spec_3"].startswith("ERROR: functional-spec already had 2 review rounds")
    assert "record these first: test_plan" in o["early_finish"]
    arts = run["artifacts"]
    ticket_file = Path(store.path).parent / "runs" / run["id"] / "ticket-7.md"
    assert ticket_file.exists() and ticket_file.read_text().startswith("# Work item #7: Pause a subscription")
    assert "## Acceptance criteria" in ticket_file.read_text() and arts["ticket"]["status"] == "received"
    assert {n: a["status"] for n, a in arts.items() if n != "ticket"} == {"validation": "approved", "functional-spec": "approved",
                                                        "technical-design": "approved", "test-strategy": "approved"}
    assert "**R1** (functional): pause" in arts["functional-spec"]["content"]
    assert arts["functional-spec"]["reviews"][0]["issues"] == ["C1: error behaviour missing"]
    assert "## Plan" in arts["technical-design"]["content"] and "## Unit tests" in o["doc"]["content"]
    assert (Path(store.path).parent / "runs" / run["id"] / "functional-spec.md").exists()
    # hooks: no code-changing tool and no built-in tools in the analysis phase
    assert "not been approved" in o["write_in_analysis"]["denied"]
    assert o["bash"]["hookSpecificOutput"]["permissionDecision"] == "deny"
    # validation against the graph
    assert [s["node_id"] for s in run["scope"]["seeds"]][:2] == [f"class:{INV}ProductService", f"class:{INV}Product"]
    assert "seed class:inventory/x.inv.DoesNotExist (not in graph)" in o["scope"]["dropped"]
    assert run["impact"]["new_dependencies"][0]["to_module"] == "inventory"
    assert [(v["addition"], v["target"]) for v in run["impact"]["boundary_violations"]] == [("usage.checkPaused", f"class:{INV}Status")]
    # plan: listed production file auto-added, named class reported back, re-recorded by the agent
    assert o["plan1"]["auto_added_to_analysis"] == [f"class:{INV}StatusMachine"]
    assert {x["node_id"] for x in o["plan1"]["named_but_not_analysed"]} >= {f"class:{INV}InventoryApp"}
    assert f"class:{INV}InventoryApp" in [s["node_id"] for s in run["scope"]["seeds"]]
    assert run["plan"]["steps"][0]["node_ids"] == [f"class:{INV}ProductService", "new:pause", "new:usage.checkPaused"]
    assert [w["file"] for w in run["plan_warnings"]] == ["README.md"]
    # test plan: case redirected into the existing test class; bogus rerun dropped
    t2 = next(c for c in run["test_plan"]["cases"] if c["id"] == "T2")
    assert t2["test_class"] == f"class:{INV}ProductServiceTest" and t2["redirected_from"] == "ProductServicePauseTest"
    assert run["test_plan"]["rerun"] == [f"method:{INV}ProductServiceTest#patch_rejectsSameStatus()"]
    assert o["finish"]["status"] == "handed to human approval" and run["risk"]["level"] in ("LOW", "MEDIUM", "HIGH")
    msgs = [e["message"] for e in store.events(run["id"])]
    assert msgs[0].startswith("Work item #7 received") and msgs[-1].startswith("Waiting for human approval")
    assert any(m.startswith("BMAD team started: orchestrator (haiku), validator (haiku), analyst (haiku), architect (haiku), "
                            "qa (haiku), reviewer (haiku)") for m in msgs)
    assert any(m.startswith("Reviewer: functional-spec round 1 → REJECTED: C1: error behaviour missing") for m in msgs)
    # UI graph still works from the recorded data
    viz = run_graph(store.load_graph(), run)
    by_id = {n["id"]: n for n in viz["nodes"]}
    assert by_id["ticket:7"]["status"] == "ticket" and by_id["new:pause"]["status"] == "new"
    # gate
    with pytest.raises(ValueError):
        p.decide(run["id"], "implementation", "approved", "user:default/x", None)
    done = p.decide(run["id"], "analysis", "approved", "user:default/reviewer", "looks right")
    assert done["state"] == "approved" and done["gates"][1]["status"] == "ready"


def test_agent_that_stops_early_fails_the_run_with_what_is_missing(indexed, tmp_path):
    store, ix, repo, _ = indexed

    def lazy(spec, call):
        call("record_requirements", REQUIREMENTS)
        return "ran out", 0.9
    run = make_pipeline(store, repo, tmp_path, {"analysis": lazy}).start(7, background=False)
    assert run["state"] == "failed"
    assert "missing: scope, plan, test_plan, risk" in run["error"]["message"]
    assert run["requirements"]["summary"] == "pause"


def test_record_tools_enforce_order(indexed, tmp_path):
    store, ix, repo, _ = indexed
    seen = {}

    def out_of_order(spec, call):
        seen["plan"] = call("record_plan", plan(["inventory/src/main/java/x/inv/ProductService.java"]))
        seen["finish"] = call("finish_analysis", {"summary": "x"})
        return "", 0
    make_pipeline(store, repo, tmp_path, {"analysis": out_of_order}).start(7, background=False)
    assert seen["plan"].startswith("ERROR: record_scope first")
    assert "record these first" in seen["finish"]


def test_agent_setup_models_skills_and_isolation(indexed, tmp_path):
    store, ix, repo, _ = indexed
    p = make_pipeline(store, repo, tmp_path)
    p.start(7, background=False)
    spec = p.runner.specs[0]
    agents = analysis_agents()
    assert spec.model == "haiku" and {k: a.model for k, a in agents.items()} == {
        "validator": "haiku", "analyst": "haiku", "architect": "haiku", "qa": "haiku", "reviewer": "haiku"}
    # agent files name LiteLLM models; with the gateway off (tests) the fallback model is used
    assert load_agent("coder").model == "ci-coder" and load_agent("code-reviewer").model == "ci-code-reviewer"
    assert load_agent("coder").run_model == "haiku" and load_agent("code-reviewer").run_model == "sonnet"
    # the user's rule: only the code reviewer uses Sonnet; every other agent uses Haiku
    from changeintel.agentic.agents import AGENTS_DIR
    sonnet = sorted(p.stem for p in AGENTS_DIR.glob("*.md") if p.stem != "README" and load_agent(p.stem).run_model != "haiku")
    assert sonnet == ["code-reviewer"]
    from changeintel.llm_gateway import DEFAULT_MODELS        # ...and what gateway-setup creates in LiteLLM
    assert sorted(n for n, m in DEFAULT_MODELS.items() if "haiku" not in m) == ["ci-code-reviewer"]
    assert set(DEFAULT_MODELS) - {"ci-assistant"} == {load_agent(p.stem).model for p in AGENTS_DIR.glob("*.md") if p.stem != "README"}
    assert agents["analyst"].prompt.startswith("You are the Analyst")              # instructions come from agents/analyst.md
    assert all(a.background is False for a in agents.values())            # foreground: the orchestrator waits
    assert spec.max_budget_usd <= 1.0
    for name in [*spec.skills, *(s for a in agents.values() for s in (a.skills or []))]:
        assert (PROJECT_ROOT / "skills" / name / "SKILL.md").exists(), name
        assert (PROJECT_ROOT / ".claude" / "skills" / name / "SKILL.md").exists(), name   # the link the SDK reads
    opts = SdkRunner.build_options(spec)
    assert opts.strict_mcp_config is True and opts.setting_sources == ["project"]
    assert set(opts.tools) <= {"Skill", "Task"}
    assert all(t.startswith("mcp__ci__") or t in ("Skill", "Task") for t in opts.allowed_tools)
    # every subagent's tools are pre-approved, or its calls would be refused by the permission prompt
    for a in agents.values():
        assert set(a.tools) <= set(opts.allowed_tools), a.description[:30]
    assert "mcp__ci__validate_ticket" in opts.allowed_tools and "mcp__ci__apply_patch" not in opts.allowed_tools
    assert opts.max_budget_usd == spec.max_budget_usd and opts.model == "haiku"


def test_api_end_to_end(indexed, tmp_path, monkeypatch):
    from changeintel.api import Context, Settings, create_app
    store, ix, repo, _ = indexed
    fx = tmp_path / "items.json"
    fx.write_text(json.dumps([TICKET]))
    monkeypatch.setenv("CI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CI_REPO_URL", "https://github.com/example/mini-engine")
    monkeypatch.setenv("CI_SERVICE_TOKEN", "s3cret")
    ctx = Context(Settings(), llm=ScriptedRunner({"analysis": happy_script}), boards=FixtureBoards(fx))
    ctx.store, ctx.indexer = store, ix
    ctx.pipeline = make_pipeline(store, repo, tmp_path)
    client = TestClient(create_app(ctx))
    assert client.get("/repo").status_code == 401
    h = {"x-ci-token": "s3cret"}
    assert {m["name"] for m in client.get("/repo", headers=h).json()["modules"]} >= {"inventory", "usage"}
    imp = client.post("/impact", json={"seeds": [{"node_id": f"class:{INV}Product", "change": "schema"}]}, headers=h).json()
    assert imp["impact"]["counts"]["cross_service"] == 1
    rid = client.post("/tickets/7/runs", headers=h).json()["id"]
    ctx.pipeline._threads[rid].join(timeout=30)
    assert client.get(f"/runs/{rid}", headers=h).json()["state"] == "awaiting_approval"
    ok = client.post(f"/runs/{rid}/decision", json={"decision": "approved", "actor": "user:default/r"}, headers=h).json()
    assert ok["state"] == "approved"


def test_validation_pauses_for_answers_then_resumes_the_same_session(indexed, tmp_path):
    store, ix, repo, _ = indexed

    def first(spec, call):
        if spec.resume is None:
            out = call("validate_ticket", {"verdict": "needs_answers", "assumptions": [], "questions": [
                {"id": "Q1", "question": "Is the 12-month window rolling or per calendar year?", "blocking": True},
                {"id": "Q2", "question": "Should support staff be able to override?", "blocking": False}]})
            assert out.startswith("PAUSED")
            return "paused", 0.05
        assert "Q1: rolling" in spec.prompt
        assert json.loads(call("validate_ticket", {"verdict": "clear", "assumptions": [], "questions": [
            {"id": "Q1", "question": "Is the 12-month window rolling or per calendar year?", "blocking": True}]}))["status"] == "validated"
        return happy_script(spec, call)

    p = make_pipeline(store, repo, tmp_path, {"analysis": first})
    run = p.start(7, background=False)
    assert run["state"] == "awaiting_answers" and run["pause_for_answers"] == ["Q1"]
    assert "**Q1** (blocking)" in run["artifacts"]["validation"]["content"]
    with pytest.raises(ValueError):
        p.answer(run["id"], {"Q2": "no"}, "user:default/po", background=False)      # Q1 is required
    done = p.answer(run["id"], {"Q1": "rolling", "Q2": "no"}, "user:default/po", background=False)
    assert done["state"] == "awaiting_approval"
    assert p.runner.specs[1].resume == "scripted-analysis-1"                         # same agent session
    assert done["clarifications"]["Q1"]["by"] == "user:default/po"
    assert "Answer (user:default/po): rolling" in done["artifacts"]["validation"]["content"]
    assert done["llm_cost_usd"] == round(0.05 + 0.42, 4)


def test_runner_nudges_an_agent_that_ends_its_turn_too_early(indexed, tmp_path):
    store, ix, repo, _ = indexed

    def delegates_and_stops(spec, call):
        call("validate_ticket", {"verdict": "clear", "questions": [], "assumptions": []})
        return "I've started the analyst; I'll continue when it reports back.", 0.01

    run = make_pipeline(store, repo, tmp_path, {"analysis": delegates_and_stops,
                                                "analysis:nudge": happy_script}).start(7, background=False)
    assert run["state"] == "awaiting_approval" and run["agent_session"]["turns"] == 2


def test_usage_limit_pauses_the_run_and_resume_continues_the_session(indexed, tmp_path):
    store, ix, repo, _ = indexed

    def hits_limit(spec, call):
        if spec.resume is None:
            call("validate_ticket", {"verdict": "clear", "questions": [], "assumptions": []})
            call("record_requirements", REQUIREMENTS)
            return "You've hit your 5-hour limit · resets 4:50pm (Asia/Calcutta)", 0.02
        assert "Already recorded: validation, requirements" in spec.prompt
        return happy_script(spec, call)

    p = make_pipeline(store, repo, tmp_path, {"analysis": hits_limit, "analysis:nudge": hits_limit})
    run = p.start(7, background=False)
    assert run["state"] == "paused_limit" and "resets 4:50pm" in run["limit_message"]
    assert len(p.runner.specs) == 1                       # no nudges into an exhausted limit
    assert run["requirements"]["summary"] == "pause"      # work so far is kept
    with pytest.raises(ValueError):
        p.answer(run["id"], {}, "u", background=False)       # a limit pause is not waiting for answers
    done = p.resume(run["id"], "user:default/dev", background=False)
    assert done["state"] == "awaiting_approval" and p.runner.specs[1].resume == "scripted-analysis-1"


def _agent_file(d, fname, **over):
    meta = {"name": fname, "kind": "subagent", "description": "d", "model": "haiku",
            "tools": ["get_ticket"], "skills": ["validate-ticket"], "max_turns": 5}
    meta.update(over)
    import yaml
    (d / f"{fname}.md").write_text("---\n" + yaml.safe_dump(meta) + "---\nDo the job.\n")


def test_agent_files_are_validated_with_clear_errors(tmp_path):
    _agent_file(tmp_path, "analyst")
    a = load_agent("analyst", tmp_path)
    assert a.tools == ["get_ticket"] and a.instructions == "Do the job."
    _agent_file(tmp_path, "analyst", model="gpt-4")
    with pytest.raises(AgentFileError, match="model 'gpt-4'"):
        load_agent("analyst", tmp_path)
    _agent_file(tmp_path, "analyst", tools=["apply_patch"])            # planning roles may not edit code
    with pytest.raises(AgentFileError, match="not-allowed tools \\['apply_patch'\\]"):
        load_agent("analyst", tmp_path)
    _agent_file(tmp_path, "analyst", skills=["no-such-skill"])
    with pytest.raises(AgentFileError, match="skills not found"):
        load_agent("analyst", tmp_path)
    _agent_file(tmp_path, "analyst", name="other")
    with pytest.raises(AgentFileError, match="must match the file name"):
        load_agent("analyst", tmp_path)
    _agent_file(tmp_path, "code-reviewer", kind="main", tools=["git_diff", "apply_patch"])   # reviewers stay read-only
    with pytest.raises(AgentFileError, match="apply_patch"):
        load_agent("code-reviewer", tmp_path)


def test_all_shipped_agent_files_load():
    for name in ["orchestrator", "validator", "analyst", "architect", "qa", "reviewer", "coder", "code-reviewer"]:
        load_agent(name)
