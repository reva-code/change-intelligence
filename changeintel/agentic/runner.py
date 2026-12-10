"""The only place that talks to the Claude Agent SDK.

A session spec describes one agent session (system prompt, task, tools, subagents, skills, hooks, limits).
`SdkRunner` runs it with ClaudeSDKClient; tests use a scripted runner that calls the same tool handlers.
Auth: the user's own Claude Code login (no API key) - ANTHROPIC_API_KEY is removed from the environment so
the bundled CLI uses that login. With the LiteLLM gateway on, `spec.env` points the session at LiteLLM (which
forwards that login) and carries the run's virtual key; LiteLLM then decides the model and enforces the budget.
"""
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from ..llm_gateway import budget_exceeded

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent   # holds skills/ (and the .claude/skills link to it)
LIMIT_RE = __import__("re").compile(r"hit your .{0,20}limit|usage limit|session limit|rate limit|resets \d", __import__("re").I)


def usage_limited(text: str) -> str | None:
    """The CLI reports an exhausted Claude subscription as a normal reply; return that reply when it is one."""
    return text.strip()[:200] if text and LIMIT_RE.search(text) and len(text) < 400 else None


@dataclass
class SessionSpec:
    name: str                              # "analysis" | "implementation" | "repair"
    system_prompt: str
    prompt: str
    server: Any                            # SDK MCP server config ("ci")
    tools: list                            # SdkMcpTool objects (handlers usable by scripted runners)
    tool_names: list[str]                  # allowed ci tools for the main agent
    model: str
    max_turns: int
    max_budget_usd: float | None           # None: LiteLLM enforces the run's budget instead
    skills: list[str] = field(default_factory=list)
    agents: dict = field(default_factory=dict)   # name -> AgentDefinition
    hooks: dict = field(default_factory=dict)
    pre_hook: Callable | None = None       # the PreToolUse callback, for scripted runners
    resume: str | None = None              # session id to continue (repairs/follow-ups/answers)
    nudge: str | None = None               # sent when the session ends before `finished()` is true
    finished: Callable[[], bool] | None = None
    max_nudges: int = 2
    env: dict = field(default_factory=dict)  # extra environment for the Claude Code process (LiteLLM gateway)


@dataclass
class SessionResult:
    ok: bool
    subtype: str
    text: str
    cost_usd: float
    turns: int
    session_id: str | None
    denials: list = field(default_factory=list)


class Runner(Protocol):
    def run(self, spec: SessionSpec) -> SessionResult: ...


class SdkRunner:
    def run(self, spec: SessionSpec) -> SessionResult:
        return asyncio.run(self._run(spec))

    @staticmethod
    def build_options(spec: SessionSpec):
        from claude_agent_sdk import ClaudeAgentOptions
        return ClaudeAgentOptions(
            system_prompt=spec.system_prompt,
            model=spec.model,
            cwd=str(PROJECT_ROOT),
            setting_sources=["project"],                  # only this project's .claude (skills); not ~/.claude
            skills=spec.skills or None,
            tools=["Skill", "Task"] if spec.agents else ["Skill"],   # no Bash/Read/Edit/Write/Web
            mcp_servers={"ci": spec.server},
            strict_mcp_config=True,                       # no personal MCP servers / claude.ai connectors
            # auto-approve the main agent's tools AND every subagent's tools: otherwise a subagent's calls fall
            # through to a permission prompt nobody can answer and are refused (hooks still decide what runs)
            allowed_tools=sorted({f"mcp__ci__{n}" for n in spec.tool_names}
                                 | {t for a in (spec.agents or {}).values() for t in (a.tools or [])}
                                 | {"Skill", "Task"}),
            agents=spec.agents or None,
            hooks=spec.hooks or None,
            max_turns=spec.max_turns,
            max_budget_usd=spec.max_budget_usd,
            permission_mode="default",
            resume=spec.resume,
            env=dict(spec.env or {}),
        )

    async def _run(self, spec: SessionSpec) -> SessionResult:
        from claude_agent_sdk import ClaudeSDKClient, ResultMessage
        os.environ.pop("ANTHROPIC_API_KEY", None)        # use the user's Claude Code login
        opts = self.build_options(spec)
        result = SessionResult(False, "no_result", "", 0.0, 0, None)
        cost, turns = 0.0, 0
        async with ClaudeSDKClient(options=opts) as client:
            prompt, nudges = spec.prompt, 0
            while True:
                await client.query(prompt)
                async for m in client.receive_response():
                    if isinstance(m, ResultMessage):
                        cost = max(cost, float(m.total_cost_usd or 0))   # cumulative within the session
                        turns += m.num_turns or 0
                        result = SessionResult(ok=not m.is_error, subtype=m.subtype or "", text=(m.result or "")[:4000],
                                               cost_usd=cost, turns=turns, session_id=m.session_id,
                                               denials=[d.get("tool_name") if isinstance(d, dict) else str(d)
                                                        for d in (m.permission_denials or [])])
                # the agent ended its turn: keep it going until the workflow is really finished (bounded)
                if (spec.finished is None or spec.finished() or not spec.nudge or nudges >= spec.max_nudges
                        or result.subtype != "success" or not result.ok
                        or (spec.max_budget_usd is not None and cost >= spec.max_budget_usd)
                        or usage_limited(result.text) or budget_exceeded(result.text)):
                    break
                nudges += 1
                prompt = spec.nudge
        return result


class ScriptedRunner:
    """Test double: `script(spec, call)` drives the session by calling tools through the real PreToolUse hook."""

    def __init__(self, scripts: dict[str, Callable]):
        self.scripts = scripts
        self.specs: list[SessionSpec] = []

    def run(self, spec: SessionSpec) -> SessionResult:
        self.specs.append(spec)
        by_name = {t.name: t for t in spec.tools}

        def call(tool_name: str, args: dict | None = None):
            args = args or {}
            full = f"mcp__ci__{tool_name}"
            if spec.pre_hook is not None:
                verdict = asyncio.run(spec.pre_hook({"tool_name": full, "tool_input": args}, None, None))
                if verdict.get("hookSpecificOutput", {}).get("permissionDecision") == "deny":
                    return {"denied": verdict["hookSpecificOutput"]["permissionDecisionReason"]}
            if tool_name not in by_name:
                return {"denied": f"{tool_name} is not available in this session"}
            out = asyncio.run(by_name[tool_name].handler(args))
            return out["content"][0]["text"]

        text, cost = self.scripts[spec.name](spec, call)
        nudges = 0
        while spec.finished is not None and not spec.finished() and spec.nudge and nudges < spec.max_nudges \
                and f"{spec.name}:nudge" in self.scripts:
            nudges += 1
            t2, c2 = self.scripts[f"{spec.name}:nudge"](spec, call)
            text, cost = t2, cost + c2
        return SessionResult(True, "success", text, cost, 1 + nudges, f"scripted-{spec.name}-{len(self.specs)}")
