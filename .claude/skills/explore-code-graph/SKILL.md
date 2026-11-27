---
name: explore-code-graph
description: How to explore the subscription-engine code graph cheaply with the ci tools. Use whenever you need to find code relevant to a change.
---
# Explore the code graph

Cheapest first:
1. `search_graph` with several terms in one query (identifiers, enum constants, endpoint path words). Filter with
   `kinds` when you know what you want (class, method, endpoint, table, event).
2. `node_details` on the 3-8 most promising classes: methods, stereotype, and relations (who calls, injects, tests,
   mocks, persists it; which endpoints it exposes).
3. `facts` for a module when you need its conventions (exception handler, Flyway next file, scheduling enabled,
   HTTP client beans, URL config keys).
4. `endpoints` when new code must call another service: cite the endpoint id.
5. `read_source` only for the 1-3 classes you will actually change. It is the most expensive call.

Facts about this repository
- Services talk over HTTP through config base URLs (e.g. usage -> inventory on :8084). Never import another
  service's classes; there is no shared code except common-lib.
- Tests are skipped by the root pom; the platform runs them itself and compares with a recorded baseline.
