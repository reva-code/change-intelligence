"""Loads the BMAD team from `agents/*.md` (one file per agent: YAML settings + instructions) and builds the SDK
session specs from it.

Analysis:  orchestrator -> validator -> analyst -> architect -> qa      (reviewer after analyst, architect, qa)
Build:     coder -> code-reviewer -> debug (the coder's session, resumed)

Files say WHO does WHAT with which tools and skills, and name the agent's LiteLLM model (`ci-<role>`). Which
real model that is, and the run's budget, are set in the LiteLLM Admin UI (see llm_gateway.py). With the gateway
off, `fallback_model` (haiku | sonnet | opus) is used and the CI_*_BUDGET_USD caps apply. Hooks, the scope guard
and the approval gates stay in code: an instruction file cannot loosen them.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml
from claude_agent_sdk import AgentDefinition

from .. import llm_gateway
from .runner import PROJECT_ROOT, SessionSpec

AGENTS_DIR = Path(os.environ.get("CI_AGENTS_DIR", PROJECT_ROOT / "agents"))
SKILLS_DIR = PROJECT_ROOT / "skills"      # visible folder; .claude/skills is a link to it (where the SDK looks)
MODELS = {"haiku", "sonnet", "opus"}                 # Claude Code's own names (gateway off)
GATEWAY_MODEL = re.compile(r"^ci-[a-z0-9][a-z0-9-]*$")  # LiteLLM model names (gateway on)
SUBAGENTS = ["validator", "analyst", "architect", "qa", "reviewer"]
ANALYSIS_BUDGET_USD = float(os.environ.get("CI_ANALYSIS_BUDGET_USD", "1.0"))
CODE_REVIEW_BUDGET_USD = float(os.environ.get("CI_CODE_REVIEW_BUDGET_USD", "0.3"))

ANALYSIS_TOOLS = {"get_ticket", "glossary", "search_graph", "node_details", "read_source", "endpoints", "facts",
                  "impact", "validate_ticket", "record_requirements", "record_scope", "record_plan",
                  "test_intelligence", "record_test_plan", "read_artifact", "record_review", "finish_analysis"}
IMPL_TOOLS = {"read_file", "search_code", "search_graph", "apply_patch", "compile", "run_tests", "git_diff"}
REVIEW_TOOLS = {"read_file", "search_code", "git_diff", "read_artifact", "record_code_review"}
TOOLSETS = {"orchestrator": ANALYSIS_TOOLS, "coder": IMPL_TOOLS, "code-reviewer": REVIEW_TOOLS,
            **{n: ANALYSIS_TOOLS for n in SUBAGENTS}}


class AgentFileError(ValueError):
    pass


@dataclass
class AgentFile:
    name: str
    kind: str
    description: str
    model: str
    tools: list[str]
    skills: list[str]
    max_turns: int
    instructions: str
    path: Path
    fallback_model: str = ""

    @property
    def run_model(self) -> str:
        """The model a session uses: the LiteLLM name with the gateway on, else the fallback."""
        if GATEWAY_MODEL.match(self.model):
            return self.model if llm_gateway.enabled() else self.fallback_model
        return self.model


def load_agent(name: str, agents_dir: Path | None = None) -> AgentFile:
    path = (agents_dir or AGENTS_DIR) / f"{name}.md"
    if not path.exists():
        raise AgentFileError(f"agent file missing: {path}")
    text = path.read_text()
    if not text.startswith("---"):
        raise AgentFileError(f"{path.name}: must start with a '---' YAML header")
    _, header, body = text.split("---", 2)
    meta = yaml.safe_load(header) or {}
    a = AgentFile(name=meta.get("name", ""), kind=meta.get("kind", ""), description=str(meta.get("description", "")).strip(),
                  model=str(meta.get("model", "")), tools=list(meta.get("tools") or []), skills=list(meta.get("skills") or []),
                  max_turns=int(meta.get("max_turns") or 10), instructions=body.strip(), path=path,
                  fallback_model=str(meta.get("fallback_model") or ""))
    problems = []
    if a.name != name:
        problems.append(f"name '{a.name}' must match the file name '{name}'")
    if a.kind not in ("main", "subagent"):
        problems.append("kind must be 'main' or 'subagent'")
    if GATEWAY_MODEL.match(a.model):
        if a.fallback_model not in MODELS:
            problems.append(f"fallback_model must be one of {sorted(MODELS)} (used when the LiteLLM gateway is off)")
    elif a.model not in MODELS:
        problems.append(f"model '{a.model}' must be a LiteLLM model name (ci-...) or one of {sorted(MODELS)}")
    unknown = [t for t in a.tools if t not in TOOLSETS.get(name, set())]
    if unknown:
        problems.append(f"unknown or not-allowed tools {unknown}; allowed: {sorted(TOOLSETS.get(name, set()))}")
    missing = [s for s in a.skills if not (SKILLS_DIR / s / "SKILL.md").exists()]
    if missing:
        problems.append(f"skills not found in skills/: {missing}")
    if not a.instructions:
        problems.append("instructions (the text under the header) are empty")
    if not 1 <= a.max_turns <= 100:
        problems.append("max_turns must be between 1 and 100")
    if problems:
        raise AgentFileError(f"{path.name}: " + "; ".join(problems))
    return a


def agent_config(agents_dir: Path | None = None) -> dict:
    """Which setup a run used: each agent's model, and a fingerprint of every agent and skill file, so runs made
    before and after a change can be compared ("cfg-1a2b3c4")."""
    import hashlib
    d = agents_dir or AGENTS_DIR
    files = sorted(d.glob("*.md")) + sorted(SKILLS_DIR.glob("*/SKILL.md"))
    h = hashlib.sha256()
    for f in files:
        h.update(f.name.encode() + b"\0" + f.read_bytes())
    models = {p.stem: load_agent(p.stem, d).run_model for p in sorted(d.glob("*.md")) if p.stem != "README"}
    out = {"models": models}
    gw = llm_gateway.get()
    if gw is not None:          # a model changed in the LiteLLM UI is a different setup too
        try:
            real = gw.models()
            out["resolved"] = {m: real.get(m, "?") for m in sorted(set(models.values()))}
            h.update(json.dumps(out["resolved"], sort_keys=True).encode())
        except llm_gateway.GatewayError:
            out["resolved"] = {}
    return {"id": "cfg-" + h.hexdigest()[:7], **out}


def analysis_agents(agents_dir: Path | None = None) -> dict:
    out = {}
    for name in SUBAGENTS:
        a = load_agent(name, agents_dir)
        out[name] = AgentDefinition(description=a.description, prompt=a.instructions,
                                    tools=[f"mcp__ci__{t}" for t in a.tools] + ["Skill"], model=a.run_model,
                                    maxTurns=a.max_turns, skills=a.skills, background=False)
    return out


def analysis_spec(run: dict, server, tools, hooks, pre_hook, resume: str | None = None, prompt: str | None = None) -> SessionSpec:
    t = run["ticket"]
    o = load_agent("orchestrator")
    return SessionSpec(
        name="analysis", system_prompt=o.instructions,
        prompt=prompt or (f"Run the BMAD analysis for Azure DevOps work item #{t['id']}: {t['title']}. Follow the "
                          "bmad-workflow skill and finish with finish_analysis."),
        server=server, tools=tools, tool_names=o.tools, model=o.run_model, max_turns=o.max_turns,
        max_budget_usd=float(run.get("budget_usd", ANALYSIS_BUDGET_USD)),
        skills=o.skills, agents=analysis_agents(), hooks=hooks, pre_hook=pre_hook, resume=resume,
        nudge="You have not finished. Continue the bmad-workflow from where you stopped, waiting for each subagent, "
              "until finish_analysis succeeds (or validate_ticket paused the run).")


def implementation_spec(name: str, prompt: str, server, tools, hooks, pre_hook, budget: float,
                        resume: str | None = None) -> SessionSpec:
    c = load_agent("coder")
    return SessionSpec(
        name=name, system_prompt=c.instructions, prompt=prompt, server=server, tools=tools, tool_names=c.tools,
        model=c.run_model, max_turns=c.max_turns if name == "implementation" else min(c.max_turns, 25),
        max_budget_usd=budget, skills=c.skills, hooks=hooks, pre_hook=pre_hook, resume=resume)


def code_review_spec(prompt: str, server, tools, hooks, pre_hook) -> SessionSpec:
    r = load_agent("code-reviewer")
    return SessionSpec(
        name="code_review", system_prompt=r.instructions, prompt=prompt, server=server, tools=tools,
        tool_names=r.tools, model=r.run_model, max_turns=r.max_turns, max_budget_usd=CODE_REVIEW_BUDGET_USD,
        skills=r.skills, hooks=hooks, pre_hook=pre_hook,
        nudge="You have not recorded your verdict. Finish the review and call record_code_review once.")


def repair_prompt(payload: dict) -> str:
    return ("REVIEW FIX / REPAIR / FOLLOW-UP PASS. Load the repair-test-failures skill. Details:\n" + json.dumps(payload, default=str))
