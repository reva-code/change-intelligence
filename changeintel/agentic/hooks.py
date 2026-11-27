"""Hooks: rules the agent cannot talk its way around, plus the timeline feed.

PreToolUse
  - phase gate: in the analysis phase no code-changing tool exists; if one is ever requested it is denied
  - scope guard: apply_patch is re-checked against the approved plan before it runs; blocked changes are denied
  - built-in tools other than Skill/Task are denied (the session should not have them anyway)
PostToolUse / SubagentStart / SubagentStop
  - one timeline event per subagent start/stop and skill load (tool calls log themselves in their handlers)
"""
from __future__ import annotations

from typing import Callable

ALLOWED_BUILTINS = {"Skill", "Task", "Agent"}
WRITE_TOOLS = {"mcp__ci__apply_patch", "mcp__ci__compile", "mcp__ci__run_tests"}


def deny(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def make_hooks(phase: str, emit: Callable[[str, str, str, dict], None], guard=None, stage_for: Callable[[], str] | None = None):
    """phase: 'analysis' or 'implementation'. guard: ScopeGuard for the implementation phase."""
    stage = stage_for or (lambda: "implementation" if phase == "implementation" else "retrieval")

    async def pre(inp, tool_use_id, ctx):
        name = inp.get("tool_name", "")
        args = inp.get("tool_input") or {}
        if not name.startswith("mcp__ci__") and name not in ALLOWED_BUILTINS:
            emit(stage(), "warning", f"Denied built-in tool {name} (not available to this agent)", {"tool": name})
            return deny(f"{name} is not available; use the ci tools")
        if phase in ("analysis", "review") and name in WRITE_TOOLS:
            emit(stage(), "warning", f"Denied {name}: no code may change before human approval", {"tool": name})
            return deny("the analysis has not been approved; no code may be changed" if phase == "analysis"
                        else "reviewers never change code")
        if phase == "implementation" and name == "mcp__ci__apply_patch" and guard is not None:
            v = guard.check_path(str(args.get("path", "")))
            if v["decision"] == "block":
                emit("implementation", "warning", f"Scope guard denied {v['path']}: {'; '.join(v['reasons'])}",
                     {"tool": name, **v})
                return deny("BLOCKED by the scope guard: " + "; ".join(v["reasons"]) + ". Do not retry this change.")
        if name == "Skill":
            emit(stage(), "agent", f"Loaded skill {args.get('skill') or args.get('name') or args}", {"skill": args})
        if name in ("Task", "Agent"):
            who = args.get("subagent_type") or args.get("agent") or "subagent"
            emit(stage(), "agent", f"Delegated to {who}: {str(args.get('description') or args.get('prompt') or '')[:160]}",
                 {"subagent": who})
        return {}

    async def subagent_stop(inp, tool_use_id, ctx):
        emit(stage(), "agent", f"Subagent {inp.get('agent_type') or 'subagent'} finished", {})
        return {}

    from claude_agent_sdk import HookMatcher
    return {"PreToolUse": [HookMatcher(matcher=None, hooks=[pre])],
            "SubagentStop": [HookMatcher(matcher=None, hooks=[subagent_stop])]}, pre
