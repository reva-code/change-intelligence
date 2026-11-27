---
name: review-code
description: BMAD Code Reviewer - judge the Coder's real diff against the acceptance contract and the technical design, reading from disk. Use whenever asked to review code.
---
# Review the code

Never trust the Coder's summary: read what is actually on disk.

1. `read_artifact functional-spec` (contract C1..Cn) and `read_artifact technical-design`.
2. `git_diff` for the full change; `read_file` for any file you need in full context.
3. For each contract item: is it implemented, correctly, and covered by a test in the diff? Check error paths,
   limits and boundaries, transaction/persistence of new fields, null handling, and that existing behaviour is not
   broken. Check the change stays inside the design (no unrelated edits, no other service's internals).
4. Call `record_code_review` once: **APPROVED**, or **REJECTED** with issues naming the contract id, the file and
   what is wrong ("C2, ProductService.java: pauses older than 12 months are still counted"). Only real defects.
