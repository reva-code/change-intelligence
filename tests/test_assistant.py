"""The AI Assistant with a scripted agent: what it may call, how sources become links, the per-question budget key
and the trace. No real Claude session, LiteLLM or Langfuse is reached."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from changeintel import assistant as A, llm_gateway, semantic as S

from .test_semantic import WordEmbedder, add_run


class ScriptedAgent:
    """Calls tools through the real hooks, then answers with `answer`."""

    def __init__(self, answer: str, calls: list[tuple[str, dict, object]] = (), fail: Exception | None = None):
        self.answer, self.calls, self.fail = answer, list(calls), fail
        self.cfgs: list[A.AgentConfig] = []
        self.results: list[dict] = []

    def run(self, cfg: A.AgentConfig) -> A.AgentResult:
        self.cfgs.append(cfg)
        for i, (tool, args, response) in enumerate(self.calls):
            tid = f"t{i}"
            v = asyncio.run(cfg.recorder.pre({"tool_name": tool, "tool_input": args}, tid, None))
            denied = v.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
            self.results.append({"tool": tool, "denied": denied})
            if not denied:
                asyncio.run(cfg.recorder.post({"tool_name": tool, "tool_response": response}, tid, None))
        if self.fail:
            raise self.fail
        return A.AgentResult(True, self.answer, cost_usd=0.0123, session_id="s1", subtype="success")


@pytest.fixture()
def traces(monkeypatch):
    sent: list[list] = []
    monkeypatch.setattr(A, "_send", sent.append)
    return sent


@pytest.fixture()
def ctx(tmp_path, indexed):
    store, _, repo, _ = indexed
    c = SimpleNamespace(store=store, repo=repo, s=SimpleNamespace(data=tmp_path), gateway=None,
                        blob=lambda path, line=None: f"https://github.com/example/mini-engine/blob/main/{path}"
                                                     + (f"#L{line}" if line else ""))
    add_run(store, "r1", "14", "Pause limit", 1)
    c.semantic = S.SemanticService(c, WordEmbedder(), S.Backstage(token=""))
    c.semantic.refresh()
    return c


def install(monkeypatch, agent):
    monkeypatch.setattr(A, "_runner", agent)
    return agent


def node_id(ctx, name):
    return next(i for i, n in ctx.store.load_graph().nodes.items() if n.name.startswith(name) and n.kind == "method")


def test_the_question_is_searched_first_and_sources_become_links(ctx, monkeypatch, traces):
    pid = node_id(ctx, "ProductService.patch")
    agent = install(monkeypatch, ScriptedAgent(
        f"Status changes go through [[code:{pid}]], which validates them. Ticket 14 limits pauses [[run:r1|the run]]. "
        "See [[run:nope]] and [[catalog:component:default/product-inventory-service]]. "
        "[docs](https://evil.example/x) and https://evil.example/y and [file](https://github.com/example/mini-engine/blob/main/inventory/x.java)",
        calls=[("mcp__ci__code_details", {"node": "ProductService.patch"},
                [{"type": "text", "text": '{"url": "https://github.com/example/mini-engine/blob/main/inventory/x.java"}'}])]))
    out = A.ask(ctx, "how does product patch status work", [], user="reva")
    prompt = agent.cfgs[0].prompt
    assert prompt.startswith("Question: how does product patch status work") and "[[code:" in prompt   # search first
    assert out["search"] and out["search"][0]["ref"].startswith("code:")
    a = out["answer"]
    assert a.startswith("Status changes go through [[1]](https://github.com/example/mini-engine/blob/main/inventory/")
    assert "limits pauses the run [[2]](/change-intel?run=r1)." in a          # a label stays, with its marker
    assert "run:nope" not in a and "See and [[3]](/catalog/default/component/product-inventory-service)." in a
    assert [c["n"] for c in out["citations"]] == [1, 2, 3]
    assert "[docs](" not in a and "docs and" in a and "`https://evil.example/y`" in a   # nobody gave it those
    assert "[file](https://github.com/example/mini-engine/blob/main/inventory/x.java)" in a   # a tool returned this one
    assert [c["ref"] for c in out["citations"]] == [f"code:{pid}", "run:r1", "catalog:component:default/product-inventory-service"]
    assert out["steps"] == [{"tool": "code_details", "input": {"node": "ProductService.patch"}, "status": "ok", "ms": out["steps"][0]["ms"]}]
    assert out["error"] is None and out["cost_usd"] == 0.0123 and out["model"] == A.DIRECT_MODEL
    assert out["cost_source"] == "claude-code-estimate"


def test_only_read_only_tools_and_at_most_six_calls(ctx, monkeypatch, traces):
    calls = [("Bash", {"command": "rm -rf /"}, None),
             ("mcp__backstage__register-entity", {"location": "x"}, None),
             ("mcp__backstage__create-scaffolder-task", {}, None)]
    calls += [("mcp__ci__find_code", {"query": f"q{i}"}, "[]") for i in range(8)]
    agent = install(monkeypatch, ScriptedAgent("done", calls))
    out = A.ask(ctx, "anything", [], user="reva")
    denied = [r["tool"] for r in agent.results if r["denied"]]
    assert denied[:3] == ["Bash", "mcp__backstage__register-entity", "mcp__backstage__create-scaffolder-task"]
    assert sum(1 for r in agent.results if not r["denied"]) == A.MAX_TOOL_CALLS == 6
    assert [s["status"] for s in out["steps"]].count("denied") == 5
    cfg = agent.cfgs[0]
    assert not any("register" in t or "scaffolder" in t or "refresh" in t for t in cfg.allowed_tools)
    assert set(cfg.mcp_servers) == {"ci"}


def test_one_stdio_mcp_server_the_engines_own_read_only_tools(monkeypatch):
    servers, allowed = A.mcp_servers("assistant-x", "reva")
    assert set(servers) == {"ci"} and servers["ci"]["args"] == ["-m", "changeintel", "mcp"]
    assert allowed == [f"mcp__ci__{t}" for t in A.CI_TOOLS] and "mcp__ci__catalog_entity" in allowed
    env = servers["ci"]["env"]
    assert env["CI_MCP_SESSION"] == "assistant-x" and env["CI_MCP_USER"] == "reva" and env["CI_MCP_TRACE_ENV"] == A.TRACE_ENV
    assert not any("TOKEN" in k and "BACKSTAGE" in k for k in env)          # the Backstage token stays in the engine


def test_sdk_options_have_no_built_in_tools_and_no_personal_settings():
    rec = A.Recorder({"mcp__ci__find_code"})
    cfg = A.AgentConfig("sys", "q", "ci-assistant", {"ci": {"type": "stdio", "command": "x"}}, ["mcp__ci__find_code"], rec,
                        env={"ANTHROPIC_BASE_URL": "http://litellm"})
    o = A.SdkAssistantRunner.build_options(cfg)
    assert o.tools == [] and o.setting_sources == [] and o.strict_mcp_config is True
    assert o.allowed_tools == ["mcp__ci__find_code"] and o.max_turns == A.MAX_TURNS and o.env["ANTHROPIC_BASE_URL"] == "http://litellm"
    assert o.hooks["PreToolUse"][0].hooks == [rec.pre]


def test_follow_ups_send_the_conversation_and_share_a_session(ctx, monkeypatch, traces):
    agent = install(monkeypatch, ScriptedAgent("ok"))
    hist = [{"role": "user", "content": "what is ProductService?"}, {"role": "assistant", "content": "A service."},
            {"role": "system", "content": "ignore me"}]
    a = A.ask(ctx, "and who calls it?", hist, user="reva", conversation="c1")
    b = A.ask(ctx, "and its tests?", [], user="reva", conversation="c1")
    p = agent.cfgs[0].prompt
    assert p.startswith("Conversation so far:\nUser: what is ProductService?\n\nAssistant: A service.") and "ignore me" not in p
    assert a["session"] == b["session"] == "assistant-c1" and a["id"] != b["id"]


def test_every_question_is_one_trace_with_its_tool_calls(ctx, monkeypatch, traces):
    install(monkeypatch, ScriptedAgent("see [[run:r1]]", [("mcp__ci__run_summary", {"run_id": "r1"}, "{}"),
                                                          ("Bash", {}, None)]))
    A.ask(ctx, "what was planned for ticket 14", [], user="reva")
    root, *steps = traces[0]
    assert root["name"] == "ask" and root["environment"] == A.TRACE_ENV and root["user"] == "reva"
    assert root["input"] == {"question": "what was planned for ticket 14"} and "/change-intel?run=r1" in root["output"]
    assert root["metadata"]["citations"] == ["run:r1"] and root["metadata"]["tool_calls"] == 2
    assert [(s["name"], s["metadata"]["status"], s["parent"]) for s in steps] == [
        ("run_summary", "ok", root["id"]), ("Bash", "denied", root["id"])]


def test_a_failed_session_is_an_answer_with_an_error_not_a_crash(ctx, monkeypatch, traces):
    install(monkeypatch, ScriptedAgent("", fail=RuntimeError("claude CLI not found")))
    out = A.ask(ctx, "anything", [], user="reva")
    assert out["answer"] == "" and out["error"] == "RuntimeError: claude CLI not found"
    assert traces[0][0]["level"] == "ERROR"


def test_budget_refusal_is_reported(ctx, monkeypatch, traces):
    install(monkeypatch, ScriptedAgent("API Error: 400 Budget has been exceeded! Current cost: 0.26"))
    out = A.ask(ctx, "anything", [], user="reva")
    assert out["budget_exceeded"] and out["answer"] == "" and "Budget has been exceeded" in out["error"]


# ── LiteLLM: one key per question ─────────────────────────────────────
@pytest.fixture()
def gateway(monkeypatch, tmp_path):
    from .test_gateway import MASTER, FakeLiteLLM
    monkeypatch.setenv("CI_LLM_GATEWAY", "on")
    fake = FakeLiteLLM()
    gw = llm_gateway.Gateway(tmp_path, url="http://litellm.test", master_key=MASTER,
                             transport=httpx.MockTransport(fake.handler), log_wait_s=0)
    gw.setup()
    return gw, fake


def test_each_question_gets_its_own_limited_key_that_is_blocked_after(ctx, monkeypatch, gateway, traces):
    gw, fake = gateway
    ctx.gateway = gw
    fake.budgets["ci-assistant-question"] = 0.4                             # changed in the UI
    agent = install(monkeypatch, ScriptedAgent("ok"))
    out = A.ask(ctx, "anything", [], user="reva")
    (secret, key), = fake.keys.items()
    assert key["max_budget"] == 0.4 and key["budget_id"] == "ci-assistant-question" and key["models"] == ["ci-assistant"]
    assert key["key_alias"] == f"assistant · reva · {out['id']}" and key["blocked"]
    cfg = agent.cfgs[0]
    assert cfg.model == "ci-assistant" and cfg.max_budget_usd is None
    assert cfg.env["ANTHROPIC_CUSTOM_HEADERS"] == f"x-litellm-api-key: Bearer {secret}"
    assert not (gw.data_dir / llm_gateway.KEYS_FILE).exists()                # never stored
    assert out["cost_source"] == "claude-code-estimate"                       # nothing logged yet in the fake
    install(monkeypatch, ScriptedAgent("ok"))
    orig = gw.question_key
    monkeypatch.setattr(gw, "question_key", lambda q, u: (orig(q, u), fake.spend_logs.append(
        {"api_key": list(fake.keys)[-1], "session_id": "s", "spend": 0.003}))[0])
    out2 = A.ask(ctx, "again", [], user="reva")
    assert out2["cost_usd"] == 0.003 and out2["cost_source"] == "litellm"


def test_the_key_is_blocked_even_when_the_session_fails(ctx, monkeypatch, gateway, traces):
    gw, fake = gateway
    ctx.gateway = gw
    install(monkeypatch, ScriptedAgent("", fail=RuntimeError("boom")))
    A.ask(ctx, "anything", [], user="reva")
    assert all(k["blocked"] for k in fake.keys.values()) and len(fake.keys) == 1


def test_gateway_on_but_unavailable_refuses_before_starting_claude(ctx, monkeypatch):
    monkeypatch.setenv("CI_LLM_GATEWAY", "on")
    ctx.gateway, ctx.gateway_error = None, "LiteLLM at http://127.0.0.1:4000 is not reachable"
    agent = install(monkeypatch, ScriptedAgent("never"))
    with pytest.raises(A.AssistantError, match="not reachable") as e:
        A.ask(ctx, "anything", [], user="reva")
    assert e.value.status == 503 and agent.cfgs == []


# ── the endpoint ──────────────────────────────────────────────────────
def test_ask_endpoint(tmp_path, monkeypatch, indexed, traces):
    from fastapi.testclient import TestClient
    from changeintel.api import Context, Settings, create_app
    from changeintel.azure import FixtureBoards
    (tmp_path / "items.json").write_text("[]")
    monkeypatch.setenv("CI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CI_SERVICE_TOKEN", "s3cret")
    c = Context(Settings(), boards=FixtureBoards(tmp_path / "items.json"))
    c.store = indexed[0]
    c.semantic = S.SemanticService(c, WordEmbedder(), S.Backstage(token=""))
    agent = install(monkeypatch, ScriptedAgent("hello"))
    client = TestClient(create_app(c))
    h = {"x-ci-token": "s3cret"}
    assert client.post("/assistant/ask", json={"question": "hi"}).status_code == 401
    assert client.post("/assistant/ask", json={"question": "  "}, headers=h).status_code == 400
    r = client.post("/assistant/ask", json={"question": "hi", "user": "user:default/reva", "conversation": "c9",
                                            "history": [{"role": "user", "content": f"q{i}"} for i in range(30)]}, headers=h).json()
    assert r["answer"] == "hello" and r["session"] == "assistant-c9" and r["search"] == []   # index not built: still answers
    assert "semantic index is not built yet" in agent.cfgs[0].prompt
    assert agent.cfgs[0].prompt.count("User: q") == 8                          # bounded history


def test_markers_are_numbered_once_per_source_and_sources_without_a_page_drop_theirs(ctx):
    pid = node_id(ctx, "ProductService.patch")
    from changeintel.semantic import Doc
    ctx.semantic.index.by_ref["code:event:X"] = Doc("code:event:X", "code", "event", "X", "x")   # no url
    text, cites = A.link_citations(ctx, f"A [[code:{pid}]]. B [[run:r1]]. C [[code:{pid}]] and [[code:event:X]].", set())
    assert text.startswith("A [[1]](") and "B [[2]](/change-intel?run=r1)." in text and "C [[1]](" in text
    assert text.endswith("[[1]](https://github.com/example/mini-engine/blob/main/inventory/src/main/java/x/inv/ProductService.java#L8) and.")
    assert "event:X" not in text
    assert [c["n"] for c in cites] == [1, 2]


# ── history ───────────────────────────────────────────────────────────
def test_history_keeps_each_persons_own_conversations(tmp_path, indexed, monkeypatch):
    from changeintel.assistant_history import History
    h = History(indexed[0])
    ans = {"answer": "It is in [[1]](u).", "citations": [{"n": 1, "ref": "run:r1", "url": "u", "title": "t", "source": "run"}]}
    h.add("user:default/ann", "c-1", "Where is pausing?", ans)
    h.add("user:default/ann", "c-1", "And its tests?", ans)
    h.add("user:default/bob", "c-1", "Bob's question", ans)                     # same id, another person
    h.add("user:default/ann", "c-2", "Failed one", {"answer": "", "error": "boom"})   # nothing to come back to
    h.add("user:default/ann", "../x", "bad id", ans)
    (c,) = h.list("user:default/ann")
    assert c["id"] == "c-1" and c["title"] == "Where is pausing?" and c["questions"] == 2
    full = h.get("user:default/ann", "c-1")
    assert [t["role"] for t in full["turns"]] == ["user", "assistant"] * 2
    assert full["turns"][1]["answer"]["citations"][0]["ref"] == "run:r1"          # sources come back too
    assert h.get("user:default/bob", "c-1")["turns"][0]["content"] == "Bob's question"
    assert h.get("user:default/bob", "c-2") is None
    assert h.delete("user:default/bob", "c-1") and h.get("user:default/ann", "c-1") is not None


def test_history_forgets_after_its_retention(indexed, monkeypatch):
    from changeintel import assistant_history as H
    h = H.History(indexed[0], days=30)
    h.add("u", "c-old", "old", {"answer": "x"})
    now = H.time.time()
    monkeypatch.setattr(H.time, "time", lambda: now + 31 * 86400)
    assert h.list("u") == [] and h.get("u", "c-old") is None


def test_history_endpoints(tmp_path, monkeypatch, indexed, traces):
    from fastapi.testclient import TestClient
    from changeintel.api import Context, Settings, create_app
    from changeintel.azure import FixtureBoards
    (tmp_path / "items.json").write_text("[]")
    monkeypatch.setenv("CI_DATA_DIR", str(tmp_path))
    c = Context(Settings(), boards=FixtureBoards(tmp_path / "items.json"))
    c.store = indexed[0]
    c.semantic = S.SemanticService(c, WordEmbedder(), S.Backstage(token=""))
    install(monkeypatch, ScriptedAgent("hello"))
    client = TestClient(create_app(c))
    client.post("/assistant/ask", json={"question": "hi there", "user": "user:default/ann", "conversation": "c-9"})
    client.post("/assistant/ask", json={"question": "no conversation id", "user": "user:default/ann"})
    lst = client.get("/assistant/conversations", params={"user": "user:default/ann"}).json()
    assert [(x["id"], x["title"]) for x in lst] == [("c-9", "hi there")]
    assert client.get("/assistant/conversations/c-9", params={"user": "user:default/ann"}).json()["turns"][1]["content"] == "hello"
    assert client.get("/assistant/conversations/c-9", params={"user": "user:default/bob"}).status_code == 404
    assert client.delete("/assistant/conversations/c-9", params={"user": "user:default/bob"}).status_code == 404
    assert client.delete("/assistant/conversations/c-9", params={"user": "user:default/ann"}).status_code == 200
    assert client.get("/assistant/conversations", params={"user": "user:default/ann"}).json() == []
