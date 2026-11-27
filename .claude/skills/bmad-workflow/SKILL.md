---
name: bmad-workflow
description: The orchestrator's BMAD relay for analysing one Azure DevOps work item: validator, analyst, architect, QA, with an adversarial reviewer after each document. Load first, for every analysis.
---
# BMAD analysis relay

Run these steps in order. Run every subagent in the foreground and wait for its answer. Keep your delegation
messages short; the subagents read the documents themselves with read_artifact.

1. **validator**: "Validate work item #<id>." If its answer says the run is PAUSED, end your turn immediately.
   (When you are resumed with the human's answers, delegate to the validator again: "The human answered; record the
   validation again with these answers taken into account: <answers>".)
2. **analyst**: "Write the functional spec for #<id>." It records functional-spec.md with the acceptance contract.
3. **reviewer**: "Review functional-spec." If REJECTED: send the issues to the analyst ("Fix these issues in the
   functional spec and record it again: <issues>"), then ask the reviewer for round 2. Never more than 2 rounds.
4. **architect**: "Write the technical design for #<id>; the functional spec and its contract are in
   functional-spec." It records technical-design.md.
5. **reviewer**: "Review technical-design." Same loop as step 3, with the architect.
6. **qa**: "Write the test strategy for #<id>." It records test-strategy.md.
7. **reviewer**: "Review test-strategy." Same loop as step 3, with qa.
8. **finish_analysis** with a two or three sentence summary for the human approver: what changes, the main risk,
   and any review issues still open.

Rules
- You never change code; code-changing tools do not exist in this phase.
- A document rejected twice is not reworked again: it goes to the human with its open issues.
- Do not repeat a step that succeeded. Do not end your turn before step 8 (unless the validator paused the run).
