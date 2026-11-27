---
name: write-functional-spec
description: BMAD Analyst - write the functional specification as an acceptance contract (C1..Cn) and map business vocabulary to code vocabulary. Use when writing or fixing the functional spec.
---
# Write the functional specification

1. `read_artifact validation` (answers and assumptions are binding), `get_ticket`, `glossary`.
2. The **acceptance contract**: atomic, testable items with ids **C1, C2, ...** (put them in `requirements`, one
   item per acceptance criterion or implied rule, including error behaviour and configuration). Each has a kind
   (functional, validation, api, data, integration, notification, nonfunctional) and a source (title, description,
   acceptance, comment, inferred). Every later role is judged against this contract.
3. Map business words to code words (`domain_mapping`). In this repo a "subscription" is a TMF637 `Product` in
   product-inventory-service and "pause" is the `suspended` state of `ProductStatusType`. Say when a business term
   has no code counterpart.
4. search_terms: 8-20 identifiers likely in class/method/endpoint/enum names. Only real assumptions and open questions.
5. Call `record_requirements` once. If you are fixing review issues, address every issue and record again.
