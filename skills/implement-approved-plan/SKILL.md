---
name: implement-approved-plan
description: BMAD Coder - implement an approved technical design in the subscription-engine branch with the scope-guarded ci tools. Use at the start of every implementation session.
---
# Implement the approved design

- The prompt gives you the approved steps, the acceptance contract (C1..Cn) and the test cases. Implement only
  those steps, in order; deferred steps are out of scope. Every contract item must end up implemented and tested.
- Read a file before editing it. Edit with `apply_patch` (old_text must match exactly once; "" creates a file).
- The scope guard checks every edit. If it BLOCKS a change, do not retry it; stay within the plan and report it.
  Flags (database, config, unplanned file) are allowed but shown to the human reviewer.
- Follow the repository's patterns: Lombok, the module's mapper, its exception handler and TMF error DTO, the
  existing test style (Mockito unit tests, WebMvcTest slices).
- Tests go in the existing test classes named in the cases; never in test classes listed as broken.
- Pre-existing failing tests are not yours: never modify or "fix" them.
- Workflow: implement -> `compile` -> fix compile errors -> `run_tests` on the test classes you touched -> stop.
- A Code Reviewer will read your real diff against the contract, so do not claim what you did not do.
- Be economical: read only what you need; keep edits minimal.
