---
name: validate-ticket
description: BMAD Validation agent - check that a work item is clear and buildable against the real code, and raise questions before anyone designs anything. Use as the first step of every analysis.
---
# Validate the work item

1. `get_ticket`, then `glossary`; one or two `search_graph` calls to check the ticket's nouns exist in the code.
2. Look for: ambiguous rules (limits, time windows, who/what is counted), terms with no code counterpart (a field
   the data model does not have), contradictions between description and acceptance criteria, missing error
   behaviour, missing configuration defaults.
3. A question is **blocking** only if a wrong guess would make the change wrong or unsafe. Everything else becomes
   an assumption (state the assumption you will build on).
4. Call `validate_ticket` once: verdict `clear` (no blocking questions) or `needs_answers`.
5. If answers are provided to you later, call `validate_ticket` again with the same questions; answered questions
   no longer block.
Keep each question to one sentence that a product owner can answer without reading code.
