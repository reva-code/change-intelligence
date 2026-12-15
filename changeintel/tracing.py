"""Per-ticket traces in Langfuse, and the cost breakdown Backstage shows.

Layout in Langfuse (self-hosted, project "Change Intelligence"):

    session  ticket-14                                    everything ever done for work item #14
      trace  #14 analysis · <run>        [chain]          input: the work item, output: the analysis result
        stage · requirements             [span]           the engine's own steps, from the run timeline
          Validation agent needs answers  [event]
          human · answered 2 questions    [event]         who did it (the Backstage user)
        orchestrator                     [agent]          one Claude Agent SDK session
          orchestrator · turn 1          [generation]     full input/output, model, tokens, cost
          Skill / Task                   [tool]           arguments -> result
            validator                    [agent]          a subagent, with its own turns and tool calls
              validator · turn 1         [generation]
              get_ticket                 [tool]
      trace  #14 implementation · <run>  [chain]          branch, baseline, coder, code review, tests, PR

Everything is rebuilt from what the engine already keeps (the run, its timeline events, approvals) plus the SDK's
own transcripts (see transcripts.py), and sent as OpenTelemetry spans with ids derived from the run, so sending a
run again updates it instead of duplicating it. That makes one code path serve both the live export (debounced,
in a background thread, while a run is going) and the back-fill of runs made before tracing existed.

Tracing never blocks or fails a run: when Langfuse is not configured or is down, nothing is sent and the error is
logged. Settings come from the environment or from CI_LANGFUSE_ENV_FILE
(default ~/.ax-demo-secrets/langfuse-change-intel.env): LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY, LANGFUSE_HOST,
LANGFUSE_PROJECT_ID. Costs are what the same work would cost on the API ("API-equivalent"): runs use the Claude
subscription.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from . import transcripts as T

log = logging.getLogger(__name__)

ANALYSIS_STAGES = {"ticket", "requirements", "retrieval", "scope", "impact", "plan", "test_plan", "risk", "approval"}
HUMAN_TYPES = {"answer", "approval", "pr"}
MAX_TEXT = 50_000
ENVIRONMENT = "change-intelligence"
SECRET_RE = re.compile(
    r"(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-ant-[A-Za-z0-9_\-]{10,}|[sp]k-lf-[A-Za-z0-9\-]{10,}"
    r"|AKIA[0-9A-Z]{16}|eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"
    r"|(?i:(?:bearer|basic)\s+)[A-Za-z0-9+/=._\-]{20,}"
    r"|(?i:(?:password|passwd|secret|token|api[_-]?key|pat)\s*[=:]\s*)[^\s\"',;]{6,})")


def mask(value: Any) -> Any:
    if isinstance(value, str):
        v = SECRET_RE.sub(lambda m: m.group(0)[:4] + "…[masked]", value)
        return v if len(v) <= MAX_TEXT else v[:MAX_TEXT] + f"\n…[{len(v) - MAX_TEXT} more characters]"
    if isinstance(value, dict):
        return {k: mask(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask(v) for v in value]
    return value


def _hex(*parts, n: int) -> str:
    return hashlib.sha256(":".join(str(p) for p in parts).encode()).hexdigest()[:n]


def short_agent(name: str) -> str:
    return name.split(":")[-1]


# ── which agent sessions belong to a run ──────────────────────────────────────

def record_session(run: dict, res, phase: str, agent: str, model: str, started: float,
                   resumed: bool = False) -> tuple[float, float]:
    """Remember an SDK session on the run (resumes update the same entry). Returns (the session's cost so far,
    the cost added by this call). The session cost is the transcript's figure when the transcript exists: a resumed
    session reports its earlier cost again, so adding results up would double count."""
    sid = getattr(res, "session_id", None)
    if not sid:
        c = float(getattr(res, "cost_usd", 0) or 0)
        return c, c
    sessions = run.setdefault("llm_sessions", [])
    entry = next((s for s in sessions if s["session_id"] == sid), None)
    reported = float(res.cost_usd or 0)
    if entry is None:
        entry = {"session_id": sid, "phase": phase, "agent": agent, "model": model, "started": started, "cost_usd": 0.0,
                 "turns": 0, "processes": 0}
        sessions.append(entry)
    before = entry["cost_usd"]
    loaded = T.load_session(sid)
    litellm = _litellm_cost(run, sid)
    if litellm is not None:                   # ran through the LiteLLM gateway: its spend logs are the cost
        entry["cost_usd"], entry["cost_source"] = litellm, "litellm"
    elif loaded is not None and loaded.cost_usd:
        entry["cost_usd"] = round(loaded.cost_usd, 6)
    else:
        entry["cost_usd"] = round((entry["cost_usd"] + reported) if resumed or entry["processes"] else reported, 6)
    entry.update(ended=time.time(), subtype=res.subtype, turns=entry["turns"] + (res.turns or 0),
                 processes=entry["processes"] + 1)
    if agent not in entry["agent"].split(" + "):
        entry["agent"] = entry["agent"] + " + " + agent
    return entry["cost_usd"], round(max(0.0, entry["cost_usd"] - before), 6)


def _litellm_cost(run: dict, sid: str) -> float | None:
    """The session's cost from LiteLLM's spend logs (None: the run did not use the gateway, or it is unreachable)."""
    from . import llm_gateway
    gw = llm_gateway.get()
    if gw is None or not run.get("llm_gateway"):
        return None
    try:
        costs = gw.session_costs(run, wait_for=sid)
    except llm_gateway.GatewayError:
        return None
    return costs.get(sid)


def phase_cost(run: dict, phase: str) -> float:
    return round(sum(s["cost_usd"] for s in run.get("llm_sessions", []) if s["phase"] == phase), 4)


def _label_from_prompt(prompt: str) -> str | None:
    """Which of our agents a session's first prompt belongs to (None: not one of ours, e.g. a manual test)."""
    p = prompt.lstrip()
    if p.startswith("REVIEW FIX") or p.startswith("REPAIR"):
        return "coder"
    if p.startswith("{") and '"round"' in p[:40]:
        return "code-reviewer"
    if "BMAD analysis" in p or p.startswith("Analyse Azure DevOps"):
        return "orchestrator"
    if p.startswith('{"ticket"'):
        return "coder"
    return None


def run_sessions(run: dict, all_runs: list[dict] | None = None, directory: Path | None = None) -> list[dict]:
    """[{session_id, phase, agent}] for a run: recorded ones first, then sessions recorded by an older version of
    the engine (fields on the run / events), then unrecorded transcripts matched by time window and ticket number."""
    out: dict[str, dict] = {}
    for s in run.get("llm_sessions", []):
        out[s["session_id"]] = {"session_id": s["session_id"], "phase": s["phase"], "agent": s["agent"]}
        if s.get("cost_source") == "litellm":
            out[s["session_id"]]["litellm_cost"] = s["cost_usd"]
    a = (run.get("agent_session") or {}).get("session_id")
    if a and a not in out:
        out[a] = {"session_id": a, "phase": "analysis", "agent": "orchestrator"}
    im = run.get("implementation") or {}
    for sid in {im.get("agent_session_id"), ((im.get("agent") or {}).get("meta") or {}).get("session_id")} - {None}:
        out.setdefault(sid, {"session_id": sid, "phase": "implementation", "agent": "coder"})
    for r in im.get("code_reviews") or []:
        sid = (r.get("meta") or {}).get("session_id")
        if sid:
            out.setdefault(sid, {"session_id": sid, "phase": "implementation", "agent": "code-reviewer"})
    if all_runs is not None:
        claimed = set()
        for r in all_runs:
            claimed |= {s["session_id"] for s in r.get("llm_sessions", [])}
            claimed.add((r.get("agent_session") or {}).get("session_id"))
            rim = r.get("implementation") or {}
            claimed |= {rim.get("agent_session_id"), ((rim.get("agent") or {}).get("meta") or {}).get("session_id")}
        for sid in T.session_ids(directory):
            if sid in claimed or sid in out:
                continue
            start, prompt = T.first_prompt(sid, directory)
            if start is None or _label_from_prompt(prompt) is None:
                continue
            owner = _owner(start, prompt, all_runs)
            if owner is not None and owner["id"] == run["id"]:
                label = _label_from_prompt(prompt)
                out[sid] = {"session_id": sid, "phase": "analysis" if label == "orchestrator" else "implementation",
                            "agent": label}
    return list(out.values())


def _owner(start: float, prompt: str, runs: list[dict]) -> dict | None:
    """The run an unrecorded session belongs to: among runs whose timeline has an event within 10 minutes of the
    session's start, the one with the nearest event; a run of the ticket the prompt names wins."""
    best, best_key = None, None
    for r in runs:
        ts = r.get("_event_ts") or [r["created_at"]]
        gap = min(abs(t - start) for t in ts)
        if gap > 600 or start < r["created_at"] - 5:
            continue
        tid = str(r.get("ticket_id"))
        mentions = (f"#{tid}:" in prompt or f"#{tid} " in prompt or f'"id": "{tid}"' in prompt
                    or f"work item {tid}" in prompt or f"work item #{tid}" in prompt)
        key = (not mentions, gap)
        if best_key is None or key < best_key:
            best, best_key = r, key
    return best


# ── the trace of one run ───────────────────────────────────────────────────────

class Obs(dict):
    """One Langfuse observation (becomes one OTel span)."""


def _obs(run_id, key, trace_id, parent, name, typ, start, end, **kw) -> Obs:
    o = Obs(id=_hex(run_id, key, n=16), trace_id=trace_id, parent=parent, name=name, type=typ,
            start=float(start), end=float(max(end or start, start)))
    o.update({k: v for k, v in kw.items() if v is not None})
    return o


def load_runs(store) -> list[dict]:
    runs = []
    for r in store.list_runs(limit=10_000):
        full = store.get_run(r["id"])
        if full:
            full["_event_ts"] = [t for (t,) in store.conn().execute("SELECT ts FROM events WHERE run_id=?", (r["id"],))]
            runs.append(full)
    return runs


ACTIVE_STATES = {"running", "implementing", "testing", "repairing", "publishing"}
STATUS_LEVEL = {"failed": "ERROR", "paused": "WARNING"}


def legacy_trace_ids(run_id: str) -> list[str]:
    """Trace ids of earlier layouts (one trace per run phase; the run timeline trace), to delete them from Langfuse."""
    return [_hex(run_id, ph, "trace", n=32) for ph in ("analysis", "implementation", "timeline")]


def _session_status(run: dict, sid: str, sess: T.Session, is_last: bool) -> tuple[str, str | None]:
    """completed | failed | paused | running, and why."""
    from .agentic.runner import usage_limited
    turns = [it for it in sess.main.items if isinstance(it, T.Turn)]
    last_text = "".join(b.get("text", "") for b in (turns[-1].output if turns else []) if b["type"] == "text")
    if turns and turns[-1].model == "<synthetic>" and usage_limited(last_text):
        return "paused", usage_limited(last_text)
    entry = next((e for e in run.get("llm_sessions", []) if e["session_id"] == sid), None)
    if entry and entry.get("subtype") not in (None, "success"):
        return "failed", f"the agent session ended with {entry['subtype']}"
    state = run.get("state")
    if is_last:
        if state == "paused_limit":
            return "paused", run.get("limit_message")
        if state == "failed":
            return "failed", (run.get("error") or "the run failed")[:300] if isinstance(run.get("error"), str) else "the run failed"
        if state in ACTIVE_STATES and time.time() - sess.end < 180:
            return "running", None
    return "completed", None


def _run_status(run: dict) -> str:
    st = run.get("state") or ""
    if st == "failed":
        return "failed"
    if st == "paused_limit":
        return "paused"
    if st in ACTIVE_STATES:
        return "running"
    if st.startswith("awaiting") or st in ("ready_for_pr", "needs_review"):
        return "waiting"
    return "completed"


def build_run(store, run_id: str, all_runs: list[dict] | None = None, directory: Path | None = None) -> dict:
    """Everything known about one run as Langfuse observations + a cost/steps summary.

    One trace per agent session (orchestrator, coder, code-reviewer) and one per model call made before transcripts
    were kept (claude CLI), named "#14 · run 4 · coder". All of a ticket's traces share the Langfuse session
    ticket-<n>; Langfuse adds the costs up per trace and per session."""
    run = store.get_run(run_id)
    if run is None:
        raise KeyError(run_id)
    events = store.events(run_id)
    approvals = store.approvals(run_id)
    tid = str(run["ticket_id"])
    ticket = run.get("ticket") or {}
    acted = [(e["ts"], e["data"]["actor"]) for e in events if isinstance(e.get("data"), dict) and e["data"].get("actor")]
    acted += [(a["ts"], a["actor"]) for a in approvals if a.get("actor")]
    acted += [(e["ts"], m.group(1)) for e in events if e["type"] in HUMAN_TYPES
              for m in [re.match(r"(user:\S+)", e["message"])] if m]
    user = min(acted)[1] if acted else None          # the first person who acted on the run
    state = run.get("state")
    run_no = store.run_number(run_id)                # "#14 · run 4 · coder": readable, unlike the run id
    cfg = run.get("agent_config") or {"id": "baseline", "models": {}}   # runs before setups were recorded: baseline
    label_run = f"#{tid} · run {run_no}"

    obs: list[Obs] = []
    steps: list[dict] = []
    agents: dict[tuple, dict] = {}
    traces: list[dict] = []
    phase_cost_: dict[str, float] = {}

    def phase_of_stage(stage):
        return "analysis" if (stage or "ticket") in ANALYSIS_STAGES else "implementation"

    def add_trace(trace_id, name, kind, agent, phase, status, start, end, cost, reason=None):
        traces.append({"trace_id": trace_id, "name": name, "kind": kind, "agent": agent, "phase": phase,
                       "status": status, "reason": reason, "start": start, "end": end, "cost_usd": round(cost, 6)})
        phase_cost_[phase] = phase_cost_.get(phase, 0.0) + cost

    def trace_attrs(name, kind, agent, phase, status, inp=None, out=None):
        return {"name": name, "session": f"ticket-{tid}", "user": user,
                "tags": [f"ticket-{tid}", f"run {run_no}", f"agent:{agent}", phase, f"status:{status}", kind,
                         f"config:{cfg['id']}"],
                "input": inp, "output": out,
                "metadata": {"run_id": run_id, "run_no": run_no, "ticket": tid, "title": ticket.get("title"),
                             "agent": agent, "phase": phase, "status": status, "kind": kind, "run_state": state,
                             "config": cfg["id"], "models": cfg.get("models") or None}}

    sessions = []
    for s in run_sessions(run, all_runs, directory):
        loaded = T.load_session(s["session_id"], directory=directory, cost_override=s.get("litellm_cost"))
        if loaded is not None:
            sessions.append((s, loaded))
    with_transcript = {s["session_id"] for s, _ in sessions}
    analysis_sid = (run.get("agent_session") or {}).get("session_id")
    last_sid = max(sessions, key=lambda x: x[1].end)[1].session_id if sessions else None

    # engine stages and human actions: in the run's summary only (not sent as traces)
    stages: dict[str, dict] = {}
    for e in events:
        data = e.get("data") if isinstance(e.get("data"), dict) else {}
        meta = data.get("meta") or {}
        sid = meta.get("session_id") or (analysis_sid if e["message"].startswith("Agent session ended") else None)
        if e["type"] == "llm" and meta.get("cost_usd") and sid not in with_transcript:
            # 2. a model call made before transcripts were kept (claude CLI pipeline): its own trace
            cost = float(meta["cost_usd"])
            dur = float(meta.get("duration_s") or 0)
            pname = phase_of_stage(e.get("stage"))
            label = f"{e.get('stage')} (claude CLI)"
            t_id = _hex(run_id, "cli", e["id"], "trace", n=32)
            name = f"{label_run} · {label}"
            o = _obs(run_id, f"ev{e['id']}", t_id, None, label, "generation", e["ts"] - dur, e["ts"],
                     output=e["message"], model=meta.get("model"), cost={"total": cost},
                     metadata={"stage": e.get("stage"), "turns": meta.get("num_turns") or meta.get("turns"),
                               "note": "made before full transcripts were kept"},
                     trace=trace_attrs(name, "cli-call", label, pname, "completed", out=e["message"]))
            obs.append(o)
            add_trace(t_id, name, "cli-call", label, pname, "completed", e["ts"] - dur, e["ts"], cost)
            a = agents.setdefault((pname, label), {"phase": pname, "agent": label, "model": meta.get("model"), "turns": 0,
                                                   "tool_calls": 0, "input_tokens": 0, "output_tokens": 0,
                                                   "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": 0.0, "runs": 0})
            a["cost_usd"] += cost
            a["turns"] += int(meta.get("num_turns") or meta.get("turns") or 1)
            a["runs"] += 1
            steps.append({"phase": pname, "kind": "agent", "name": label, "detail": e["message"][:200],
                          "model": meta.get("model"), "start": e["ts"] - dur, "end": e["ts"], "cost_usd": cost,
                          "trace_id": t_id})
            continue
        stage = e.get("stage") or "run"
        st = stages.setdefault(stage, {"start": e["ts"], "end": e["ts"], "n": 0})
        st["end"] = e["ts"]
        st["n"] += 1
        human = e["type"] in HUMAN_TYPES or (e["type"] == "phase2" and data.get("actor"))
        if human or e["type"] in ("gate", "question"):
            steps.append({"phase": phase_of_stage(stage), "kind": "human" if human else "gate", "name": e["message"][:160],
                          "start": e["ts"], "end": e["ts"], "cost_usd": 0.0})
    for stage, st in stages.items():
        steps.append({"phase": phase_of_stage(stage), "kind": "engine", "name": stage.replace("_", " "), "start": st["start"],
                      "end": st["end"], "cost_usd": 0.0, "detail": f"{st['n']} timeline events"})

    # 3. one trace per agent session
    for s, sess in sessions:
        pname = s["phase"]
        label = s["agent"].split(" + ")[0]
        t_id = _hex(run_id, "session", sess.session_id, "trace", n=32)
        root = _hex(run_id, "session", sess.session_id, n=16)
        status, reason = _session_status(run, sess.session_id, sess, sess.session_id == last_sid)
        name = f"{label_run} · {label}"
        obs.append(_obs(run_id, f"session:{sess.session_id}", t_id, None, label, "agent", sess.start, sess.end,
                        input=sess.main.prompt, output=sess.main.final_text, model=sess.main.model,
                        metadata={"session_id": sess.session_id, "agent_file": f"agents/{label}.md", "status": status},
                        level=STATUS_LEVEL.get(status), status=reason,
                        trace=trace_attrs(name, "agent-session", label, pname, status, sess.main.prompt,
                                          sess.main.final_text)))
        obs[-1]["id"] = root
        _agent_obs(obs, run_id, t_id, root, sess.main, label, agents, pname, steps, top=True)
        attributed = sum(t.cost_usd for t in sess.main.turns())
        unattributed = sess.cost_usd - attributed
        if unattributed > 1e-6:                   # Claude Code's own small calls (e.g. session titles)
            obs.append(_obs(run_id, f"session:{sess.session_id}:internal", t_id, root,
                            "Claude Code internal", "generation", sess.end, sess.end, cost={"total": unattributed},
                            model=next((m for m in sess.cost_by_model if m not in {t.model for t in sess.main.turns()}), None),
                            metadata={"note": "cost Claude Code reported for its own helper calls (not an agent turn)"}))
            a = agents.setdefault((pname, "Claude Code internal"), {"phase": pname, "agent": "Claude Code internal",
                                  "model": obs[-1].get("model"), "turns": 0, "tool_calls": 0, "input_tokens": 0,
                                  "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": 0.0, "runs": 0})
            a["cost_usd"] += unattributed
        for st_ in steps:
            st_.setdefault("trace_id", t_id)
        add_trace(t_id, name, "agent-session", label, pname, status, sess.start, sess.end, sess.cost_usd, reason)

    # every step carries its trace's name and tags, so Langfuse's step list can show and filter by "#14 · run 4 · coder"
    names = {o["trace_id"]: o["trace"] for o in obs if o.get("trace")}
    for o in obs:
        o["session"] = f"ticket-{tid}"
        if user:
            o.setdefault("user", user)
        t = names.get(o["trace_id"])
        if t and not o.get("trace"):
            o["trace_name"] = t["name"]
            o["trace_tags"] = [x for x in t["tags"] if not x.startswith(("status:", "config:"))]   # stable tags only

    urls = trace_urls(tid, {t["trace_id"]: t["trace_id"] for t in traces})
    for t in traces:
        t["url"] = urls.get(t["trace_id"])
    traces.sort(key=lambda t: t["start"] or 0)
    agent_rows = sorted(agents.values(), key=lambda a: (a["phase"] != "analysis", -a["cost_usd"]))
    for a in agent_rows:
        a["cost_usd"] = round(a["cost_usd"], 6)
    steps.sort(key=lambda s: s["start"])
    total = sum(t["cost_usd"] for t in traces)
    return {
        "run_id": run_id, "ticket_id": tid, "title": ticket.get("title") or run.get("title"), "state": state,
        "created_at": run["created_at"], "total_usd": round(total, 6),
        "phases": [{"phase": k, "cost_usd": round(v, 6)} for k, v in phase_cost_.items() if k != "run"],
        "traces": traces, "by_model": _by_model(sessions, obs), "agents": agent_rows, "steps": steps,
        "sessions": [{"session_id": sess.session_id, "agent": s["agent"], "phase": s["phase"],
                      "cost_usd": round(sess.cost_usd, 6), "exact": sess.exact_cost} for s, sess in sessions],
        "langfuse": {"session_url": session_url(tid)} if settings() else None,
        "cost_basis": "API-equivalent (runs use the Claude subscription)",
        "_observations": obs,
    }


def family(model: str | None) -> str:
    m = (model or "unknown").lower()
    return next((f for f in ("opus", "sonnet", "haiku", "fable") if f in m), m)


def _by_model(sessions, obs) -> dict:
    out: dict[str, float] = {}
    for _, sess in sessions:
        for m, c in sess.cost_by_model.items():
            out[family(m)] = out.get(family(m), 0.0) + c
    for o in obs:
        if o["type"] == "generation" and o.get("cost") and "claude CLI" in o["name"]:
            m = family(o.get("model"))
            out[m] = out.get(m, 0.0) + o["cost"]["total"]
    return {k: round(v, 6) for k, v in sorted(out.items(), key=lambda kv: -kv[1])}


def _agent_obs(obs, run_id, trace_id, parent, ar: T.AgentRun, label, agents, pname, steps, top=False):
    name = label if top else ar.name
    key = (pname, name)
    row = agents.setdefault(key, {"phase": pname, "agent": name, "model": ar.model, "turns": 0, "tool_calls": 0,
                                  "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
                                  "cache_write_tokens": 0, "cost_usd": 0.0, "runs": 0, "exact": True})
    row["runs"] += 1
    own_cost = 0.0
    n = 0
    for it in ar.items:
        if isinstance(it, T.Turn):
            n += 1
            u = it.usage or {}
            row["turns"] += 1
            row["input_tokens"] += u.get("input_tokens") or 0
            row["output_tokens"] += u.get("output_tokens") or 0
            row["cache_read_tokens"] += u.get("cache_read_input_tokens") or 0
            row["cache_write_tokens"] += u.get("cache_creation_input_tokens") or 0
            row["cost_usd"] += it.cost_usd
            own_cost += it.cost_usd
            output = it.output[0]["text"] if len(it.output) == 1 and it.output[0]["type"] == "text" else it.output
            obs.append(_obs(run_id, f"turn:{it.id}:{parent}", trace_id, parent, name, "generation",
                            it.start, it.end, input=it.input, output=output, model=it.model,
                            usage={"input": u.get("input_tokens") or 0, "output": u.get("output_tokens") or 0,
                                   "cache_read_input_tokens": u.get("cache_read_input_tokens") or 0,
                                   "cache_creation_input_tokens": u.get("cache_creation_input_tokens") or 0},
                            cost={"total": it.cost_usd}, metadata={"agent": name, "turn": n, "stop_reason": it.stop_reason},
                            level="ERROR" if it.model == "<synthetic>" else None))
        else:
            row["tool_calls"] += 1
            tool = it.name.replace("mcp__ci__", "")
            tid = _hex(run_id, "tool", it.id, n=16)
            if it.subagent is not None:
                sub = it.subagent
                obs.append(_obs(run_id, f"tool:{it.id}", trace_id, parent, f"{sub.name}: {sub.description or tool}"[:120],
                                "agent", it.start, max(it.end, sub.end), input=sub.prompt or it.input,
                                output=it.output or sub.final_text, model=sub.model,
                                metadata={"subagent": sub.name, "agent_file": f"agents/{sub.name}.md", "called_by": name}))
                obs[-1]["id"] = tid
                before = len(steps)
                sub_cost = _agent_obs(obs, run_id, trace_id, tid, sub, sub.name, agents, pname, steps)
                steps.insert(before, {"phase": pname, "kind": "agent", "name": sub.name, "detail": sub.description,
                                      "model": sub.model, "start": sub.start, "end": sub.end, "cost_usd": round(sub_cost, 6),
                                      "turns": sum(1 for x in sub.items if isinstance(x, T.Turn)),
                                      "tool_calls": sum(1 for x in sub.items if isinstance(x, T.ToolCall))})
            else:
                obs.append(_obs(run_id, f"tool:{it.id}", trace_id, parent, tool, "tool", it.start, it.end,
                                input=it.input, output=it.output, metadata={"agent": name, "tool": it.name},
                                level="ERROR" if it.is_error else None,
                                status=(it.output or "")[:300] if it.is_error else None))
                obs[-1]["id"] = tid
    if top:
        steps.append({"phase": pname, "kind": "agent", "name": name, "detail": (ar.prompt or "")[:200], "model": ar.model,
                      "start": ar.start, "end": ar.end, "cost_usd": round(own_cost, 6), "turns": n,
                      "tool_calls": sum(1 for x in ar.items if isinstance(x, T.ToolCall)),
                      "note": "own turns only; subagents are listed separately"})
    return own_cost


def cost_overview(store, directory: Path | None = None) -> dict:
    """Spending across every run, and per ticket (for the Backstage overview)."""
    runs = load_runs(store)
    tickets: dict[str, dict] = {}
    by_model: dict[str, float] = {}
    total = 0.0
    for r in runs:
        try:
            b = build_run(store, r["id"], runs, directory)
        except Exception:                          # one broken run must not hide the others
            log.warning("cost summary failed for run %s", r["id"], exc_info=True)
            continue
        t = tickets.setdefault(b["ticket_id"], {"ticket_id": b["ticket_id"], "title": b["title"], "runs": 0, "cost_usd": 0.0,
                                                "analysis_usd": 0.0, "implementation_usd": 0.0, "last_run": None,
                                                "last_state": None, "session_url": session_url(b["ticket_id"])})
        t["runs"] += 1
        t["cost_usd"] += b["total_usd"]
        for ph in b["phases"]:
            t[f"{ph['phase']}_usd"] = t.get(f"{ph['phase']}_usd", 0.0) + ph["cost_usd"]
        if t["last_run"] is None or r["created_at"] > t["_created"]:
            t.update(last_run=r["id"], last_state=r.get("state"), _created=r["created_at"], title=b["title"] or t["title"])
        for m, c in b["by_model"].items():
            by_model[m] = by_model.get(m, 0.0) + c
        total += b["total_usd"]
    rows = sorted(tickets.values(), key=lambda t: -t["_created"])
    for t in rows:
        t.pop("_created", None)
        for k in ("cost_usd", "analysis_usd", "implementation_usd"):
            t[k] = round(t[k], 6)
    s = settings()
    return {"total_usd": round(total, 6), "by_model": {k: round(v, 6) for k, v in sorted(by_model.items(), key=lambda kv: -kv[1])},
            "tickets": rows, "runs": len(runs), "cost_basis": "API-equivalent (runs use the Claude subscription)",
            "langfuse": {"url": f"{s['host']}/project/{s['project_id']}" if s and s.get("project_id") else (s or {}).get("host")} if s else None}


def public_summary(b: dict) -> dict:
    return {k: v for k, v in b.items() if not k.startswith("_")}


# ── Langfuse export (OTLP/HTTP JSON) ───────────────────────────────────────────

_SETTINGS_CACHE: dict = {}


def settings() -> dict | None:
    if os.environ.get("CI_LANGFUSE", "").lower() in ("off", "0", "false"):
        return None
    keys = {"LANGFUSE_PUBLIC_KEY": "public_key", "LANGFUSE_SECRET_KEY": "secret_key", "LANGFUSE_HOST": "host",
            "LANGFUSE_PROJECT_ID": "project_id"}
    env = {v: os.environ.get(k, "") for k, v in keys.items()}
    path = os.environ.get("CI_LANGFUSE_ENV_FILE", "~/.ax-demo-secrets/langfuse-change-intel.env")
    if path and not all(env[v] for v in ("public_key", "secret_key", "host")):
        p = Path(path).expanduser()
        if p.is_file():
            for line in p.read_text().splitlines():
                k, _, v = line.strip().partition("=")
                if k in keys and not env[keys[k]]:
                    env[keys[k]] = v.strip()
    if not all(env[v] for v in ("public_key", "secret_key", "host")):
        return None
    env["host"] = env["host"].rstrip("/")
    return env


def session_url(ticket_id: str) -> str | None:
    s = settings()
    if not s or not s.get("project_id"):
        return None
    return f"{s['host']}/project/{s['project_id']}/sessions/ticket-{ticket_id}"


def trace_urls(ticket_id: str, trace_ids: dict) -> dict:
    s = settings()
    if not s or not s.get("project_id"):
        return {}
    return {k: f"{s['host']}/project/{s['project_id']}/traces/{v}" for k, v in trace_ids.items()}


def _attr(k: str, v) -> dict:
    if isinstance(v, bool):
        return {"key": k, "value": {"boolValue": v}}
    if isinstance(v, int):
        return {"key": k, "value": {"intValue": str(v)}}
    if isinstance(v, float):
        return {"key": k, "value": {"doubleValue": v}}
    if isinstance(v, list) and all(isinstance(x, str) for x in v):
        return {"key": k, "value": {"arrayValue": {"values": [{"stringValue": x} for x in v]}}}
    return {"key": k, "value": {"stringValue": v if isinstance(v, str) else json.dumps(v, default=str, ensure_ascii=False)}}


def to_otel(o: Obs) -> dict:
    a = [_attr("langfuse.observation.type", o["type"]), _attr("langfuse.environment", o.get("environment") or ENVIRONMENT),
         _attr("langfuse.session.id", o["session"])]
    if o.get("user"):
        a.append(_attr("langfuse.user.id", o["user"]))
    for field, key in (("input", "langfuse.observation.input"), ("output", "langfuse.observation.output")):
        if o.get(field) not in (None, "", [], {}):
            a.append(_attr(key, mask(o[field])))
    if o.get("model"):                            # Langfuse drops non-generation spans that name a model
        a.append(_attr("langfuse.observation.model.name" if o["type"] == "generation"
                       else "langfuse.observation.metadata.model", o["model"]))
    if o.get("usage"):
        a.append(_attr("langfuse.observation.usage_details", json.dumps(o["usage"])))
    if o.get("cost"):
        a.append(_attr("langfuse.observation.cost_details", json.dumps(o["cost"])))
    if o.get("level"):
        a.append(_attr("langfuse.observation.level", o["level"]))
    if o.get("status"):
        a.append(_attr("langfuse.observation.status_message", mask(o["status"])))
    for k, v in (o.get("metadata") or {}).items():
        if v is not None:
            a.append(_attr(f"langfuse.observation.metadata.{k}", mask(v) if isinstance(v, (str, dict, list)) else v))
    if o.get("trace_name"):
        a += [_attr("langfuse.trace.name", o["trace_name"]), _attr("langfuse.trace.tags", o["trace_tags"])]
    t = o.get("trace")
    if t:
        a += [_attr("langfuse.trace.name", t["name"]), _attr("langfuse.trace.tags", t["tags"])]
        if t.get("input") is not None:
            a.append(_attr("langfuse.trace.input", mask(t["input"])))
        if t.get("output") is not None:
            a.append(_attr("langfuse.trace.output", mask(t["output"])))
        for k, v in (t.get("metadata") or {}).items():
            if v is not None:
                a.append(_attr(f"langfuse.trace.metadata.{k}", v))
    span = {"traceId": o["trace_id"], "spanId": o["id"], "name": o["name"][:200], "kind": 1,
            "startTimeUnixNano": str(int(o["start"] * 1e9)), "endTimeUnixNano": str(int(o["end"] * 1e9)),
            "attributes": a}
    if o.get("parent"):
        span["parentSpanId"] = o["parent"]
    if o.get("level") == "ERROR":
        span["status"] = {"code": 2}
    return span


def send(observations: list[Obs], cfg: dict | None = None, client=None, batch: int = 100, sent_log=None) -> int:
    """POST the observations to Langfuse's OTLP endpoint. Returns how many were sent.
    With `sent_log` (a SentLog), only observations that are new or changed since they were last sent go out:
    Langfuse stores every send and merges copies of the same id later, so re-sending unchanged ones is waste."""
    cfg = cfg or settings()
    if not cfg or not observations:
        return 0
    spans = [(o["id"], to_otel(o)) for o in observations]
    if sent_log is not None:
        spans = [(i, sp) for i, sp in spans if sent_log.changed(i, sp)]
        if not spans:
            return 0
    import httpx
    own = client is None
    client = client or httpx.Client(timeout=60)
    sent = 0
    try:
        for i in range(0, len(spans), batch):
            chunk = spans[i:i + batch]
            body = {"resourceSpans": [{"resource": {"attributes": [_attr("service.name", "change-intelligence")]},
                                       "scopeSpans": [{"scope": {"name": "change-intelligence", "version": "1"},
                                                       "spans": [sp for _, sp in chunk]}]}]}
            r = client.post(f"{cfg['host']}/api/public/otel/v1/traces", json=body,
                            auth=(cfg["public_key"], cfg["secret_key"]))
            r.raise_for_status()
            if sent_log is not None:
                sent_log.mark(chunk)
            sent += len(chunk)
    finally:
        if own:
            client.close()
    return sent


class SentLog:
    """What was last sent per observation id (a digest), kept next to the engine's data."""

    def __init__(self, store):
        self.store = store
        with store.conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS langfuse_sent (obs_id TEXT PRIMARY KEY, digest TEXT NOT NULL, ts REAL NOT NULL)")

    @staticmethod
    def digest(span: dict) -> str:
        return hashlib.sha1(json.dumps(span, sort_keys=True, default=str).encode()).hexdigest()

    def changed(self, obs_id: str, span: dict) -> bool:
        r = self.store.conn().execute("SELECT digest FROM langfuse_sent WHERE obs_id=?", (obs_id,)).fetchone()
        return r is None or r[0] != self.digest(span)

    def mark(self, chunk) -> None:
        now = time.time()
        with self.store.conn() as c:
            c.executemany("INSERT OR REPLACE INTO langfuse_sent (obs_id, digest, ts) VALUES (?,?,?)",
                          [(i, self.digest(sp), now) for i, sp in chunk])

    def forget(self) -> None:
        with self.store.conn() as c:
            c.execute("DELETE FROM langfuse_sent")


def export_run(store, run_id: str, all_runs: list[dict] | None = None, force: bool = False) -> dict:
    b = build_run(store, run_id, all_runs if all_runs is not None else load_runs(store))
    n = send(b["_observations"], sent_log=None if force else SentLog(store))
    return {"run_id": run_id, "ticket_id": b["ticket_id"], "observations": len(b["_observations"]), "sent": n,
            "cost_usd": b["total_usd"]}


def export_all(store, force: bool = False) -> list[dict]:
    runs = load_runs(store)
    return [export_run(store, r["id"], runs, force) for r in sorted(runs, key=lambda r: r["created_at"])]


class LiveExporter:
    """Sends a run again a few seconds after its timeline stops moving (and at least every 30 s while it moves).
    `notify(run_id)` is cheap and never raises; the work happens in one background thread."""

    QUIET_S = 4.0
    MAX_WAIT_S = 30.0

    def __init__(self, store):
        self.store = store
        self._pending: dict[str, tuple[float, float]] = {}    # run_id -> (first notify, last notify)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="langfuse-export", daemon=True)
        self._thread.start()

    @property
    def enabled(self) -> bool:
        return settings() is not None

    def notify(self, run_id: str) -> None:
        try:
            now = time.time()
            with self._lock:
                first, _ = self._pending.get(run_id, (now, now))
                self._pending[run_id] = (first, now)
            self._wake.set()
        except Exception:
            pass

    def flush(self, run_id: str | None = None) -> None:
        with self._lock:
            ids = [run_id] if run_id else list(self._pending)
            for r in ids:
                self._pending.pop(r, None)
        for r in ids:
            self._export(r)

    def _loop(self):
        while True:
            self._wake.wait(timeout=2.0)
            self._wake.clear()
            now = time.time()
            due = []
            with self._lock:
                for r, (first, last) in list(self._pending.items()):
                    if now - last >= self.QUIET_S or now - first >= self.MAX_WAIT_S:
                        due.append(r)
                        del self._pending[r]
            for r in due:
                self._export(r)
            if self._pending:
                time.sleep(1.0)
                self._wake.set()

    def _export(self, run_id: str):
        if not self.enabled:
            return
        try:
            export_run(self.store, run_id)
        except Exception:
            log.warning("Langfuse export failed for run %s", run_id, exc_info=True)


def reconcile(store, tickets: list[str] | None = None, tolerance: float = 0.001) -> list[dict]:
    """Make Langfuse match the engine: re-send every trace whose total cost or step count in Langfuse differs from
    what the engine knows (e.g. a later update was lost while Langfuse was overloaded), and delete traces Langfuse
    has for a ticket that the engine no longer builds. Langfuse keeps the newest version of each observation."""
    from . import langfuse_read as LR
    cfg = settings()
    if cfg is None:
        return []
    runs = load_runs(store)
    out = []
    for t in sorted({str(r["ticket_id"]) for r in runs if tickets is None or str(r["ticket_id"]) in tickets}):
        built = {}
        for r in runs:
            if str(r["ticket_id"]) == t:
                for o in build_run(store, r["id"], runs)["_observations"]:
                    built.setdefault(o["trace_id"], []).append(o)
        LR._cache.clear()
        lf = {x["traceId"]: x for x in LR.metrics([("totalCost", "sum"), ("count", "count")], ["traceId"],
                                                  [("sessionId", "=", f"ticket-{t}", "string")])}
        for trace_id, obs in built.items():
            want = sum((o.get("cost") or {}).get("total", 0) for o in obs)
            have = lf.get(trace_id, {})
            if abs((have.get("sum_totalCost") or 0) - want) > tolerance or (have.get("count_count") or 0) < len(obs):
                n = send(obs, cfg)
                SentLog(store).mark([(o["id"], to_otel(o)) for o in obs])
                out.append({"ticket": t, "trace_id": trace_id, "action": "re-sent", "observations": n,
                            "langfuse_usd": have.get("sum_totalCost") or 0, "engine_usd": want})
        for trace_id in set(lf) - set(built):
            import httpx
            httpx.delete(f"{cfg['host']}/api/public/traces/{trace_id}", auth=(cfg["public_key"], cfg["secret_key"]), timeout=30)
            out.append({"ticket": t, "trace_id": trace_id, "action": "deleted (not built by the engine)"})
    return out
