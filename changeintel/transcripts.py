"""Reads the Claude Agent SDK's own session transcripts into a tree of model turns, tool calls and subagents.

The SDK (the bundled Claude Code) writes every session to
    ~/.claude/projects/<project dir, non-alphanumerics as '-'>/<session_id>.jsonl
and each subagent it ran to <session_id>/subagents/agent-<id>.jsonl (+ .meta.json naming the agent and the Task
call that started it). The files hold the full text of every prompt, reply, tool call and tool result, the token
usage of every model turn, and 'cost-state' lines with the session's cost per model. This module only reads them.

Cost: Claude Code reports the authoritative cost per model per process (cost-state). That cost is shared out over
the model's turns in proportion to their tokens (output weighs 5x input, cache reads 0.1x, cache writes 1.25x), so
the turns always add up to exactly what Claude Code reported and no price table is needed.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .agentic.runner import PROJECT_ROOT


def transcripts_dir() -> Path:
    if os.environ.get("CI_TRANSCRIPTS_DIR"):
        return Path(os.environ["CI_TRANSCRIPTS_DIR"])
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
    return base / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(PROJECT_ROOT))


def _ts(s: str | None) -> float | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def _text(content) -> str:
    """Tool results / user content: a string or a list of blocks -> readable text."""
    if isinstance(content, str):
        return content
    out = []
    for b in content or []:
        if isinstance(b, dict):
            if b.get("type") == "text":
                out.append(b.get("text", ""))
            elif b.get("type") == "tool_result":
                out.append(_text(b.get("content")))
            else:
                out.append(json.dumps(b)[:2000])
    return "\n".join(out)


def weight(usage: dict) -> float:
    u = usage or {}
    return ((u.get("input_tokens") or 0) + 5 * (u.get("output_tokens") or 0)
            + 0.1 * (u.get("cache_read_input_tokens") or 0) + 1.25 * (u.get("cache_creation_input_tokens") or 0))


@dataclass
class Turn:
    """One model call (one API message, possibly written as several transcript lines, one per content block)."""
    id: str
    model: str
    agent: str
    start: float
    end: float
    input: list = field(default_factory=list)     # what was new since the previous turn: prompt / tool results
    output: list = field(default_factory=list)    # text, thinking and tool_use blocks
    usage: dict = field(default_factory=dict)
    stop_reason: str | None = None
    cost_usd: float = 0.0


@dataclass
class ToolCall:
    id: str
    name: str
    agent: str
    input: dict
    start: float
    end: float
    output: str | None = None
    is_error: bool = False
    subagent: "AgentRun | None" = None


@dataclass
class AgentRun:
    name: str
    model: str
    start: float
    end: float
    prompt: str = ""
    description: str = ""
    items: list = field(default_factory=list)     # Turn | ToolCall, in order
    final_text: str = ""

    def turns(self):
        for it in self.items:
            if isinstance(it, Turn):
                yield it
            elif it.subagent is not None:
                yield from it.subagent.turns()

    def tool_calls(self):
        for it in self.items:
            if isinstance(it, ToolCall):
                yield it
                if it.subagent is not None:
                    yield from it.subagent.tool_calls()

    def agents(self):
        yield self
        for it in self.items:
            if isinstance(it, ToolCall) and it.subagent is not None:
                yield from it.subagent.agents()


@dataclass
class Session:
    session_id: str
    main: AgentRun
    cost_usd: float
    cost_by_model: dict
    start: float
    end: float
    exact_cost: bool                              # False when Claude Code wrote no cost-state (cost estimated)


def _read(path: Path) -> list[dict]:
    out = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass                          # a line being written right now
    return out


def _parse_agent(entries: list[dict], name: str) -> AgentRun:
    run = AgentRun(name=name, model="", start=0.0, end=0.0)
    pending: list = []
    pending_ts: float | None = None
    turns: dict[str, Turn] = {}
    calls: dict[str, ToolCall] = {}
    last_ts = None
    for e in entries:
        t = e.get("type")
        ts = _ts(e.get("timestamp")) or last_ts
        if ts is None:
            continue
        last_ts = ts
        run.start = run.start or ts
        run.end = max(run.end, ts)
        msg = e.get("message") or {}
        if t == "user":
            c = msg.get("content")
            if isinstance(c, str):
                if not run.prompt:
                    run.prompt = c
                pending.append({"role": "user", "content": c})
            else:
                for b in c or []:
                    if b.get("type") == "tool_result":
                        tc = calls.get(b.get("tool_use_id"))
                        txt = _text(b.get("content"))
                        if tc is not None:
                            tc.output, tc.is_error, tc.end = txt, bool(b.get("is_error")), ts
                        pending.append({"role": "tool", "tool": tc.name if tc else None, "content": txt})
                    elif b.get("type") == "text":
                        if not run.prompt:
                            run.prompt = b.get("text", "")
                        pending.append({"role": "user", "content": b.get("text", "")})
            pending_ts = pending_ts or ts
        elif t == "assistant":
            mid = msg.get("id") or e.get("uuid")
            model = msg.get("model") or ""
            turn = turns.get(mid)
            if turn is None:
                turn = Turn(id=mid, model=model, agent=name, start=pending_ts or ts, end=ts, input=pending)
                turns[mid] = turn
                run.items.append(turn)
                pending, pending_ts = [], None
                if model and model != "<synthetic>":
                    run.model = run.model or model
            turn.end = ts
            turn.usage = msg.get("usage") or turn.usage
            turn.stop_reason = msg.get("stop_reason") or turn.stop_reason
            for b in msg.get("content") or []:
                bt = b.get("type")
                if bt == "text":
                    turn.output.append({"type": "text", "text": b.get("text", "")})
                    run.final_text = b.get("text", "") or run.final_text
                elif bt == "thinking" and b.get("thinking"):
                    turn.output.append({"type": "thinking", "thinking": b["thinking"]})
                elif bt == "tool_use":
                    turn.output.append({"type": "tool_use", "name": b.get("name"), "input": b.get("input")})
                    tc = ToolCall(id=b.get("id"), name=b.get("name") or "?", agent=name, input=b.get("input") or {},
                                  start=ts, end=ts)
                    calls[tc.id] = tc
                    run.items.append(tc)
    run._calls = calls                            # type: ignore[attr-defined]  (for attaching subagents)
    return run


def _costs(entries: list[dict]) -> dict[str, float]:
    """cost-state lines are cumulative within one Claude Code process; a resumed session starts a new process."""
    last: dict = {}
    for e in entries:
        if e.get("type") == "cost-state":
            k = e.get("startTime")
            if k not in last or (e.get("totalCostUSD") or 0) >= (last[k].get("totalCostUSD") or 0):
                last[k] = e
    by_model: dict[str, float] = {}
    for e in last.values():
        for model, u in (e.get("modelUsage") or {}).items():
            by_model[model] = by_model.get(model, 0.0) + float(u.get("costUSD") or 0)
    return by_model


def load_session(session_id: str, fallback_cost: float = 0.0, directory: Path | None = None,
                 cost_override: float | None = None) -> Session | None:
    """cost_override: the session's cost from another source (LiteLLM's spend logs), shared over its turns by
    tokens. Used when the session ran through the LiteLLM gateway, whose model names Claude Code cannot price."""
    d = directory or transcripts_dir()
    path = d / f"{session_id}.jsonl"
    if not path.exists():
        return None
    entries = _read(path)
    main = _parse_agent([e for e in entries if not e.get("isSidechain")], "main")
    sub_dir = d / session_id / "subagents"
    if sub_dir.is_dir():
        for meta_path in sorted(sub_dir.glob("*.meta.json")):
            try:
                meta = json.loads(meta_path.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            jl = meta_path.with_name(meta_path.name.replace(".meta.json", ".jsonl"))
            if not jl.exists():
                continue
            sub = _parse_agent(_read(jl), meta.get("agentType") or "subagent")
            sub.description = meta.get("description") or ""
            sub.model = sub.model or meta.get("model") or ""
            tc = main._calls.get(meta.get("toolUseId"))  # type: ignore[attr-defined]
            if tc is not None:
                tc.subagent = sub
            else:                                 # the Task call is not in the main file: keep it, at its time
                orphan = ToolCall(id=meta.get("toolUseId") or jl.stem, name="Agent", agent="main",
                                  input={"subagent_type": sub.name, "description": sub.description},
                                  start=sub.start, end=sub.end, output=sub.final_text, subagent=sub)
                main.items.append(orphan)
                main.items.sort(key=lambda it: it.start)
    by_model = _costs(entries)
    exact = bool(by_model)
    turns = list(main.turns())
    if cost_override is not None:
        fallback_cost, exact = cost_override, True
        by_model = {}
    if by_model:
        for model, cost in by_model.items():
            mine = [t for t in turns if t.model == model]
            total = sum(weight(t.usage) for t in mine)
            for t in mine:
                t.cost_usd = cost * weight(t.usage) / total if total else cost / len(mine)
    elif (fallback_cost or cost_override is not None) and turns:
        total = sum(weight(t.usage) for t in turns) or 1.0
        for t in turns:
            t.cost_usd = fallback_cost * weight(t.usage) / total
        by_model = {}
        for t in turns:
            by_model[t.model] = by_model.get(t.model, 0.0) + t.cost_usd
    ends = [main.end] + [a.end for a in main.agents()]
    return Session(session_id=session_id, main=main, cost_usd=sum(by_model.values()), cost_by_model=by_model,
                   start=main.start, end=max(ends), exact_cost=exact)


def first_prompt(session_id: str, directory: Path | None = None) -> tuple[float | None, str]:
    """(start time, first prompt) of a session, read cheaply (used to match unrecorded sessions to runs)."""
    path = (directory or transcripts_dir()) / f"{session_id}.jsonl"
    start = None
    try:
        with open(path) as f:
            for line in f:
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                start = start or _ts(e.get("timestamp"))
                if e.get("type") == "user":
                    c = (e.get("message") or {}).get("content")
                    return start, c if isinstance(c, str) else _text(c)
    except OSError:
        pass
    return start, ""


def session_ids(directory: Path | None = None) -> list[str]:
    d = directory or transcripts_dir()
    return sorted(p.stem for p in d.glob("*.jsonl")) if d.is_dir() else []
