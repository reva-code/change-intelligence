"""BMAD-style roles: a fixed relay of named agents, each handing a document to the next, with an adversarial
reviewer between stages.

Analysis:  validator -> analyst -> architect -> qa      (reviewer after analyst, architect, qa)
Build:     coder -> code-reviewer -> debug (the coder's session, resumed)
"""
from __future__ import annotations

import json
import os

from claude_agent_sdk import AgentDefinition

from .runner import SessionSpec

FAST = os.environ.get("CI_FAST_MODEL", "haiku")      # validation, analysis, QA, document review, orchestration
STRONG = os.environ.get("CI_STRONG_MODEL", "sonnet")  # architecture, coding, code review
ANALYSIS_BUDGET_USD = float(os.environ.get("CI_ANALYSIS_BUDGET_USD", "1.0"))
CODE_REVIEW_BUDGET_USD = float(os.environ.get("CI_CODE_REVIEW_BUDGET_USD", "0.3"))

ORCHESTRATOR_SYSTEM = """You are the orchestrator of a BMAD-style team for the subscription-engine repository (Java 17,
Spring Boot, TMF Open API microservices). You run a fixed relay of specialist agents on one Azure DevOps work item and
hand the result to a human. Load the bmad-workflow skill first and follow it exactly. You never change code.
Run every subagent in the foreground and wait for its answer before the next step. Do not end your turn until
finish_analysis succeeded or validate_ticket told you the run is paused."""

CODER_SYSTEM = """You are the Coder of a BMAD-style team. You implement an APPROVED technical design in the
subscription-engine repository using only the ci tools (no shell). Load the implement-approved-plan skill first and
follow it. For review fixes or test repairs, load the repair-test-failures skill. Finish with a short summary."""

CODE_REVIEWER_SYSTEM = """You are the Code Reviewer of a BMAD-style team. You judge the Coder's REAL changes (read from
disk with git_diff and read_file, never the Coder's claims) against the acceptance contract and the technical design.
Load the review-code skill first and follow it. You never change code. Finish by calling record_code_review once."""

_ROLE_TOOLS = {
    "validator": ["get_ticket", "glossary", "search_graph", "node_details", "validate_ticket"],
    "analyst": ["get_ticket", "glossary", "search_graph", "node_details", "facts", "read_artifact", "record_requirements"],
    "architect": ["search_graph", "node_details", "read_source", "endpoints", "facts", "impact", "read_artifact",
                  "record_scope", "record_plan"],
    "qa": ["test_intelligence", "node_details", "search_graph", "read_artifact", "record_test_plan"],
    "reviewer": ["read_artifact", "node_details", "read_source", "facts", "search_graph", "record_review"],
}


def _t(role: str) -> list[str]:
    return [f"mcp__ci__{n}" for n in _ROLE_TOOLS[role]] + ["Skill"]


def analysis_agents() -> dict:
    fg = dict(background=False)
    return {
        "validator": AgentDefinition(
            description="BMAD Validation agent. Step 1 for every ticket: checks the work item is clear and buildable "
                        "against the code, raises questions (blocking or not) and assumptions.",
            prompt="You are the Validation agent. Load the validate-ticket skill and follow it. Call validate_ticket "
                   "once (or again after answers arrive). Reply with the verdict in one line.",
            tools=_t("validator"), model=FAST, maxTurns=10, skills=["validate-ticket", "explore-code-graph"], **fg),
        "analyst": AgentDefinition(
            description="BMAD Analyst. Writes the functional specification: the acceptance contract C1..Cn and the "
                        "business-to-code mapping. Also fixes it after a review rejection.",
            prompt="You are the Analyst. Load the write-functional-spec skill and follow it. Record it with "
                   "record_requirements. Reply with the contract ids and the 10-20 most relevant node ids.",
            tools=_t("analyst"), model=FAST, maxTurns=16, skills=["write-functional-spec", "explore-code-graph"], **fg),
        "architect": AgentDefinition(
            description="BMAD Architect. Writes the technical design: what changes (scope), its impact, and the "
                        "ordered implementation plan. Also fixes it after a review rejection.",
            prompt="You are the Architect. Load the design-change skill and follow it. Record the scope with "
                   "record_scope, then the plan with record_plan, and act on what their results report. Reply with "
                   "a five-line summary.",
            tools=_t("architect"), model=STRONG, maxTurns=25, skills=["design-change", "explore-code-graph"], **fg),
        "qa": AgentDefinition(
            description="BMAD QA. Writes the test strategy against the acceptance contract, extending existing test "
                        "classes. Also fixes it after a review rejection.",
            prompt="You are QA. Load the write-test-strategy skill and follow it. Record it with record_test_plan and "
                   "reply with one line per test level.",
            tools=_t("qa"), model=FAST, maxTurns=12, skills=["write-test-strategy"], **fg),
        "reviewer": AgentDefinition(
            description="BMAD adversarial Reviewer for documents. Judges one document against the acceptance contract "
                        "and the code and records APPROVED or REJECTED with specific issues.",
            prompt="You are the Reviewer. Load the review-document skill and follow it. Call record_review once for the "
                   "document you are given and reply with the verdict and the issues.",
            tools=_t("reviewer"), model=FAST, maxTurns=10, skills=["review-document"], **fg),
    }


ORCHESTRATOR_TOOLS = ["get_ticket", "read_artifact", "finish_analysis"]


def analysis_spec(run: dict, server, tools, hooks, pre_hook, resume: str | None = None, prompt: str | None = None) -> SessionSpec:
    t = run["ticket"]
    return SessionSpec(
        name="analysis", system_prompt=ORCHESTRATOR_SYSTEM,
        prompt=prompt or (f"Run the BMAD analysis for Azure DevOps work item #{t['id']}: {t['title']}. Follow the "
                          "bmad-workflow skill and finish with finish_analysis."),
        server=server, tools=tools, tool_names=ORCHESTRATOR_TOOLS, model=FAST, max_turns=40,
        max_budget_usd=float(run.get("budget_usd", ANALYSIS_BUDGET_USD)),
        skills=["bmad-workflow"], agents=analysis_agents(), hooks=hooks, pre_hook=pre_hook, resume=resume,
        nudge="You have not finished. Continue the bmad-workflow from where you stopped, waiting for each subagent, "
              "until finish_analysis succeeds (or validate_ticket paused the run).")


def implementation_spec(name: str, prompt: str, server, tools, hooks, pre_hook, budget: float,
                        resume: str | None = None) -> SessionSpec:
    from .impl_tools import IMPL_TOOL_NAMES
    return SessionSpec(
        name=name, system_prompt=CODER_SYSTEM, prompt=prompt, server=server, tools=tools,
        tool_names=IMPL_TOOL_NAMES, model=STRONG, max_turns=60 if name == "implementation" else 25,
        max_budget_usd=budget, skills=["implement-approved-plan", "repair-test-failures"], hooks=hooks,
        pre_hook=pre_hook, resume=resume)


def code_review_spec(prompt: str, server, tools, hooks, pre_hook) -> SessionSpec:
    from .impl_tools import REVIEW_TOOL_NAMES
    return SessionSpec(
        name="code_review", system_prompt=CODE_REVIEWER_SYSTEM, prompt=prompt, server=server, tools=tools,
        tool_names=REVIEW_TOOL_NAMES, model=STRONG, max_turns=20, max_budget_usd=CODE_REVIEW_BUDGET_USD,
        skills=["review-code"], hooks=hooks, pre_hook=pre_hook,
        nudge="You have not recorded your verdict. Finish the review and call record_code_review once.")


def repair_prompt(payload: dict) -> str:
    return ("REVIEW FIX / REPAIR / FOLLOW-UP PASS. Load the repair-test-failures skill. Details:\n" + json.dumps(payload, default=str))
