"""LLM transport. Uses the local `claude` CLI (Claude subscription, no API key) in print mode with
a JSON schema, no tools and no session persistence: the model only reasons over what we pass in."""
from __future__ import annotations

import json
import os
import subprocess
import time
from typing import Callable, Protocol


class LLMError(RuntimeError):
    pass


class BudgetExceeded(LLMError):
    pass


class LLM(Protocol):
    def structured(self, stage: str, system: str, prompt: str, schema: dict) -> tuple[dict, dict]: ...


# Light stages (extraction, review of a small diff) run on the fast model; reasoning-heavy ones on the main model.
FAST_STAGES = {"requirements", "plan_review", "test_plan"}
# Hard cap per call (USD-equivalent, enforced by the CLI). Keeps one stage from eating the subscription.
STAGE_BUDGET = {"requirements": 0.10, "scope": 0.25, "plan": 0.40, "plan_review": 0.10, "test_plan": 0.15}


class ClaudeCLI:
    def __init__(self, model: str | None = None, timeout: int = 600, binary: str = "claude",
                 fast_model: str | None = None):
        self.model = model or os.environ.get("CI_LLM_MODEL", "sonnet")
        self.fast_model = fast_model or os.environ.get("CI_LLM_FAST_MODEL", "haiku")
        self.timeout = timeout
        self.binary = binary

    def model_for(self, stage: str) -> str:
        return self.fast_model if stage in FAST_STAGES else self.model

    def structured(self, stage: str, system: str, prompt: str, schema: dict) -> tuple[dict, dict]:
        model = self.model_for(stage)
        cmd = [self.binary, "-p", "--output-format", "json", "--json-schema", json.dumps(schema),
               "--tools", "", "--no-session-persistence", "--model", model, "--system-prompt", system,
               "--max-budget-usd", str(STAGE_BUDGET.get(stage, 0.25))]
        last_err = None
        for attempt in range(2):
            t0 = time.time()
            try:
                p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=self.timeout)
            except subprocess.TimeoutExpired:
                last_err = f"{stage}: timed out after {self.timeout}s"
                continue
            try:
                d = json.loads(p.stdout)
            except json.JSONDecodeError:
                last_err = f"{stage}: unparseable CLI output: {(p.stdout or p.stderr)[:300]}"
                continue
            if "budget" in str(d.get("subtype", "")) or "budget" in str(d.get("result", "")).lower():
                raise BudgetExceeded(f"{stage}: stopped at its ${STAGE_BUDGET.get(stage, 0.25)} cap")
            if "limit" in str(d.get("result", "")).lower() and d.get("is_error"):
                raise LLMError(f"{stage}: Claude usage limit reached ({str(d.get('result'))[:120]})")  # no retry
            if d.get("is_error") or "structured_output" not in d:
                last_err = f"{stage}: {str(d.get('result'))[:300]}"
                continue
            meta = {"model": model, "duration_s": round(time.time() - t0, 1),
                    "cost_usd": d.get("total_cost_usd"), "attempt": attempt + 1,
                    "prompt_chars": len(prompt) + len(system)}
            return d["structured_output"], meta
        raise LLMError(last_err or f"{stage}: failed")


class ScriptedLLM:
    """Deterministic stand-in for tests: a function per stage."""

    def __init__(self, handlers: dict[str, Callable[[str], dict]]):
        self.handlers = handlers
        self.calls: list[tuple[str, str]] = []

    def structured(self, stage: str, system: str, prompt: str, schema: dict) -> tuple[dict, dict]:
        self.calls.append((stage, prompt))
        if stage not in self.handlers:
            raise LLMError(f"no scripted handler for {stage}")
        return self.handlers[stage](prompt), {"model": "scripted", "duration_s": 0, "cost_usd": 0}
