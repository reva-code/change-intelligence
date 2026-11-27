---
name: design-change
description: BMAD Architect - write the technical design for a change in subscription-engine: scope (seeds and additions), impact, and an ordered implementation plan traced to the acceptance contract. Use when writing or fixing the technical design.
---
# Write the technical design

Read `functional-spec` first (read_artifact). Every plan step must trace to contract ids (C1..Cn) in
`requirement_ids`, and every contract item must be covered by at least one step.

## Scope (record_scope)
- seeds: existing nodes that must change and how: behavior (same signature, new logic), signature (public
  signature/contract changes), schema (data shape / persisted fields), add (gets new members), modify, remove.
- additions: new methods, endpoints, fields, enum constants, classes, migrations; short slug ids; each attached to an
  existing parent node id or another addition. `uses_node_ids`: what it calls; for another service cite its endpoint
  id (`endpoints`).
- record_scope returns the impact. A boundary violation means you planned to use another service's internal class:
  call its HTTP API with a local DTO/constant instead and record_scope again.

## Plan (record_plan)
- Ordered so the code compiles after each step: migration/domain -> service -> API -> clients -> tests.
- Each step: node_ids (existing or "new:<addition id>"), exact existing files, new files, new endpoints
  ("VERB /path"), contract ids, one-line verification.
- Use `facts`: the module's exception handler and error DTO, the next Flyway file, HTTP client beans, the config
  pattern other services use. Never put a fact in questions_for_reviewer.
- New tests go in EXISTING healthy test classes.
- record_plan reports warnings and `named_but_not_analysed` classes: if a step edits one, add its file and record the
  plan again (once).
- If you are fixing review issues, address every issue and record again.
