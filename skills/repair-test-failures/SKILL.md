---
name: repair-test-failures
description: BMAD Coder in a fix pass - address code review rejections, compile errors or new test failures, or a human's follow-up request, within the approved scope. Use in every fix, repair or follow-up pass.
---
# Fix pass

1. Read what you were given: code review issues (with contract ids and files), compile errors, new test failures, or
   the human's instructions. Diagnose before editing: read the code and the failing test.
2. Make the smallest fix for each issue. Never weaken, skip or delete a test. Never touch pre-existing failures.
3. If a new test fails exactly like the already-broken tests of its class (shared broken setup), move the test to a
   healthy test class instead of changing production code.
4. `compile`, then `run_tests` on the affected classes.
5. If you cannot fix something safely within the approved scope, stop and say which issue and why.
