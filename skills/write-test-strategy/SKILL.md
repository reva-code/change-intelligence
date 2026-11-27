---
name: write-test-strategy
description: BMAD QA - write the test strategy for a recorded design against the acceptance contract, extending existing test classes. Use when writing or fixing the test strategy.
---
# Write the test strategy

1. `read_artifact functional-spec` (the contract) and `test_intelligence` (existing test classes, what they test and
   mock, tests to update/rerun, missing tests by priority, baseline, broken test classes).
2. At least one case per contract item (C1..Cn in `requirement_ids`), per planned addition and per P1 missing test.
   Include edge cases from the contract's limits and error rules.
3. Extend existing test classes (test_class = its node id, test_class_exists = true) and name the test whose pattern
   you follow. Never use a class listed in `broken_test_classes`; pick a healthy class of the same layer.
4. rerun: existing test method ids needed as regression. Never plan to fix baseline failures.
5. Call `record_test_plan` once (again only to fix review issues). One short sentence each for given/when/then.
