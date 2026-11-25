"""LLM stage definitions: system prompt, JSON schema, and a validator per stage.

The model never sees the whole repository. Each stage receives a bounded, deterministic context
(retrieved graph nodes, outlines, snippets) and must cite graph node IDs. Validators drop anything
that does not exist in the graph and report what was dropped, so hallucinations are visible.
"""
from __future__ import annotations

import json

S = lambda **p: {"type": "object", "properties": p, "required": list(p), "additionalProperties": False}
STR = {"type": "string"}
TXT = lambda n: {"type": "string", "maxLength": n}       # free text the UI shows: keep it short
CAP = lambda item, n: {"type": "array", "items": item, "maxItems": n}
INT = {"type": "integer"}
BOOL = {"type": "boolean"}
ARR = lambda item: {"type": "array", "items": item}
ENUM = lambda *v: {"type": "string", "enum": list(v)}

COMMON = """You are one stage in a deterministic-first software change pipeline for a Java/Spring Boot
microservice repository. A static analyzer has already built a code graph; you are given excerpts of it.
Rules: cite only node IDs that appear in the input. Do not invent files, classes or endpoints that exist;
anything new must be declared as new. Prefer the repository's existing patterns.
Be terse: one or two sentences per text field, no restating of the input, no preamble."""

# ── 1. requirement extraction ─────────────────────────────────────────
REQUIREMENTS_SCHEMA = S(
    summary=TXT(400),
    change_type=ENUM("feature", "bugfix", "refactor", "config", "other"),
    requirements=CAP(S(id=STR, text=TXT(240), kind=ENUM("functional", "validation", "api", "data", "integration",
                                                   "notification", "nonfunctional"),
                       source=ENUM("title", "description", "acceptance", "comment", "inferred")), 15),
    domain_mapping=CAP(S(ticket_term=STR, code_term=STR, rationale=TXT(160)), 8),
    search_terms=CAP(STR, 20),
    assumptions=CAP(TXT(200), 6),
    open_questions=CAP(TXT(200), 6),
)
REQUIREMENTS_SYSTEM = COMMON + """
Stage: requirement extraction. Turn the work item into atomic, testable requirements (ids R1, R2, ...).
Map business vocabulary to the code vocabulary using the glossary (e.g. a business term may correspond to
an entity or a lifecycle state with a different name). search_terms are identifiers or words likely to
appear in class, method, endpoint or enum names (8-20 terms)."""


def requirements_prompt(ticket: dict, glossary: dict) -> str:
    t = {k: ticket.get(k) for k in ("id", "type", "title", "state", "priority", "tags", "description",
                                     "acceptance_criteria", "related_ids", "comments")}
    return f"WORK ITEM\n{json.dumps(t)}\n\nCODE GLOSSARY (from the graph)\n{json.dumps(glossary)}"


# ── 2. scope / seed selection ─────────────────────────────────────────
SCOPE_SCHEMA = S(
    seeds=CAP(S(node_id=STR, change=ENUM("modify", "behavior", "signature", "add", "remove", "schema"),
                reason=TXT(200), requirement_ids=ARR(STR)), 15),
    additions=CAP(S(id=STR, kind=ENUM("method", "endpoint", "field", "class", "enum_constant", "config", "migration"),
                    name=STR, parent_node_id=STR, signature=TXT(200), reason=TXT(200), requirement_ids=ARR(STR),
                    uses_node_ids=ARR(STR)), 20),
    excluded=CAP(S(node_id=STR, reason=TXT(160)), 8),
)
SCOPE_SYSTEM = COMMON + """
Stage: scope. From the candidate nodes, choose the SEEDS: existing nodes that must change, with the kind of
change (behavior = same signature, different logic; signature = public signature or contract changes;
schema = data shape / persisted fields change; add = node gets new members). Then list ADDITIONS: new
methods, endpoints, fields, enum constants, classes or migrations, each attached to an existing
parent_node_id (or to another addition's id). Addition ids are short slugs such as "pauseProduct" (no
prefix). uses_node_ids: existing node ids (or addition ids) the new element will call or depend on; when new
code calls another service over HTTP, cite that service's endpoint id from ENDPOINTS BY SERVICE. List important candidates you deliberately exclude. Keep the change minimal."""


def scope_prompt(requirements: dict, candidates: list[dict], outlines: list[dict], glossary: dict,
                 endpoints: dict[str, list[str]] | None = None) -> str:
    slim = [{k: c[k] for k in ("id", "kind", "module", "matched")} for c in candidates]
    return (f"REQUIREMENTS\n{json.dumps(requirements)}\n\n"
            f"CANDIDATE NODES (ranked by deterministic search)\n{json.dumps(slim)}\n\n"
            f"CLASS OUTLINES (methods, relations)\n{json.dumps(outlines)}\n\n"
            f"SERVICES\n{json.dumps(glossary['services'])}\n\n"
            f"ENDPOINTS BY SERVICE (cite these ids in uses_node_ids when new code calls another service)\n"
            f"{json.dumps(endpoints or {})}")


# ── 3. implementation plan ────────────────────────────────────────────
PLAN_SCHEMA = S(
    approach=TXT(500),
    steps=CAP(S(n=INT, title=TXT(90), description=TXT(600), node_ids=ARR(STR), files=ARR(STR), new_files=ARR(STR),
                new_endpoints=ARR(STR), requirement_ids=ARR(STR), depends_on=ARR(INT), verification=TXT(200)), 14),
    risks=CAP(S(risk=TXT(240), severity=ENUM("high", "medium", "low"), mitigation=TXT(240), node_ids=ARR(STR)), 8),
    out_of_scope=CAP(TXT(160), 6),
    questions_for_reviewer=CAP(TXT(240), 6),
)
PLAN_SYSTEM = COMMON + """
Stage: implementation plan. Produce ordered steps a developer (or a coding agent) can execute. Each step
cites node_ids (existing ids, or "new:<addition id>" for planned additions), the existing files it edits
(exact paths from the input) and any new files. Only touch files in the impact analysis unless a step
explains why. new_endpoints use the form "VERB /path". Order steps so the code compiles after each one where
possible (domain/state first, then service, then API, then cross-service consumers, then tests). Use the
impact analysis to call out what could break, and the provided source to stay consistent with existing code.
VERIFIED MODULE FACTS are ground truth: use the existing exception handler and error type, the next migration
file name, the existing HTTP client beans and the config/client pattern other services already use to call the
same target. Never plan to import a class that is internal to another service (see boundary_violations): call its
HTTP API and use a local DTO or constant instead. questions_for_reviewer is only for genuine product or design
decisions that the code cannot answer."""


def plan_prompt(requirements: dict, scope: dict, impact_brief: dict, sources: dict[str, str],
                facts: dict | None = None) -> str:
    src = "\n\n".join(f"--- {path}\n{code}" for path, code in sources.items())
    return (f"REQUIREMENTS\n{json.dumps(requirements)}\n\nSCOPE\n{json.dumps(scope)}\n\n"
            f"IMPACT ANALYSIS (deterministic)\n{json.dumps(impact_brief)}\n\n"
            f"VERIFIED MODULE FACTS (from the code graph; do not ask the reviewer about these)\n{json.dumps(facts or {})}\n\n"
            f"SOURCE EXCERPTS\n{src}")


# ── 3b. plan review after the impact set grew ─────────────────────────
PLAN_REVIEW_SCHEMA = S(
    step_updates=CAP(S(n=INT, description=TXT(600), files=ARR(STR), new_files=ARR(STR)), 14),
    questions_for_reviewer=CAP(TXT(240), 6),
    additional_risks=CAP(S(risk=TXT(240), severity=ENUM("high", "medium", "low"), mitigation=TXT(240), node_ids=ARR(STR)), 4),
)
PLAN_REVIEW_SYSTEM = COMMON + """
Stage: plan review. The implementation plan below touches classes the scope stage had missed. Some are already
analysed (the plan lists their files); others are only NAMED in the plan text. You get their real source.
For each named class, decide from the step text and the source whether the step really edits it: if so, add
its exact path to that step's files; if the step only uses, calls, throws or returns it, leave it out. Return ONLY what must change:
step_updates for steps whose description or files should be corrected given the real code (n = step number,
full replacement description; list the exact path of every added class the step edits in files), the full revised questions_for_reviewer list (drop any question the provided
source or VERIFIED MODULE FACTS answer; keep genuine product/design decisions), and additional_risks the newly
analysed code reveals (e.g. new downstream consumers). Empty lists are fine."""


def plan_review_prompt(plan: dict, expanded: list[dict], impact_delta: dict, sources: dict[str, str], facts: dict) -> str:
    src = "\n\n".join(f"--- {path}\n{code}" for path, code in sources.items())
    steps = [{k: s[k] for k in ("n", "title", "description", "files", "new_files")} for s in plan["steps"]]
    return (f"PLAN STEPS\n{json.dumps(steps)}\n\nCURRENT QUESTIONS FOR REVIEWER\n{json.dumps(plan['questions_for_reviewer'])}\n\n"
            f"CLASSES ADDED TO THE ANALYSIS BY THE PLAN\n{json.dumps(expanded)}\n\n"
            f"IMPACT CHANGE AFTER RE-ANALYSIS\n{json.dumps(impact_delta)}\n\n"
            f"VERIFIED MODULE FACTS\n{json.dumps(facts)}\n\nSOURCE OF THE ADDED CLASSES\n{src}")


def apply_plan_review(plan: dict, review: dict, g) -> tuple[dict, dict]:
    files_in_graph = {n.file for n in g.nodes.values() if n.kind == "file"}
    by_n = {s["n"]: s for s in plan["steps"]}
    updated, unknown = [], []
    for u in review["step_updates"]:
        st = by_n.get(u["n"])
        if st is None:
            unknown.append(u["n"])
            continue
        if u["description"]:
            st["description"] = u["description"]
        st["files"] = sorted(set(st["files"]) | {f for f in u["files"] if f in files_in_graph})
        st["new_files"] = sorted(set(st["new_files"]) | set(u["new_files"]) | {f for f in u["files"] if f not in files_in_graph})
        st["revised"] = True
        updated.append(u["n"])
    before = list(plan["questions_for_reviewer"])
    plan["questions_for_reviewer"] = review["questions_for_reviewer"]
    plan["risks"] += [{**r, "node_ids": [n for n in r["node_ids"] if n in g.nodes]} for r in review["additional_risks"]]
    return plan, {"steps_updated": updated, "unknown_steps": unknown, "questions_before": before,
                  "questions_after": plan["questions_for_reviewer"], "risks_added": len(review["additional_risks"])}


# ── 4. test plan ──────────────────────────────────────────────────────
TESTPLAN_SCHEMA = S(
    strategy=TXT(400),
    cases=CAP(S(id=STR, level=ENUM("unit", "integration", "api", "regression"), title=TXT(100), target=STR,
                test_class=STR, test_class_exists=BOOL, follows_pattern_of=STR, given=TXT(160), when=TXT(120), then=TXT(160),
                requirement_ids=ARR(STR), edge_case=BOOL), 25),
    rerun=CAP(STR, 40),
    not_covered=CAP(S(what=TXT(160), why=TXT(160)), 6),
)
TESTPLAN_SYSTEM = COMMON + """
Stage: test plan. Inspect the existing tests first and extend them: put new cases into existing test
classes when one exists for the target (test_class = its node id, test_class_exists = true) and name the
existing test whose pattern you follow (follows_pattern_of = a test method node id). Only propose a new
test class when none fits. Cover every requirement, every planned addition, and every MISSING-TEST
warning that the change touches. target = node id or "new:<addition id>". rerun = existing test method ids
that should be executed as regression. Note known baseline failures; do not plan to "fix" them."""


def testplan_prompt(requirements: dict, scope: dict, plan: dict, test_intel: dict) -> str:
    return (f"REQUIREMENTS\n{json.dumps(requirements)}\n\nSCOPE\n{json.dumps(scope)}\n\n"
            f"PLAN STEPS\n{json.dumps([{k: s[k] for k in ('n', 'title', 'node_ids')} for s in plan['steps']])}\n\n"
            f"TEST INTELLIGENCE (deterministic)\n{json.dumps(test_intel)}")


# ── validators ────────────────────────────────────────────────────────
import re as _re

_PREFIX = _re.compile(r"^(new:|add:|addition:)+")


def norm_add_id(x: str) -> str:
    """'add:ProductService.pauseProduct' / 'new:add:x' -> slug used as the addition id."""
    return _re.sub(r"[^\w.-]+", "-", _PREFIX.sub("", x)).strip("-")


def norm_ref(ref: str, g, add_ids: set[str]) -> str | None:
    """Return a graph node id, 'new:<addition id>', or None if the reference is unknown."""
    if ref in g.nodes:
        return ref
    a = norm_add_id(ref)
    if a in add_ids:
        return f"new:{a}"
    # models sometimes cite a parent-qualified name; match on the last segment
    tail = [x for x in add_ids if x.split(".")[-1] == a.split(".")[-1]]
    return f"new:{tail[0]}" if len(tail) == 1 else None


def validate_scope(scope: dict, g) -> tuple[dict, list[str]]:
    dropped = []
    for a in scope["additions"]:
        a["id"] = norm_add_id(a["id"])
    seeds = []
    for s in scope["seeds"]:
        if s["node_id"] in g.nodes:
            seeds.append(s)
        else:
            dropped.append(f"seed {s['node_id']} (not in graph)")
    add_ids = {a["id"] for a in scope["additions"]}
    additions = []
    for a in scope["additions"]:
        parent = norm_ref(a["parent_node_id"], g, add_ids)
        if parent is None:
            dropped.append(f"addition {a['id']} (parent {a['parent_node_id']} not in graph)")
            continue
        a["parent_node_id"] = parent.removeprefix("new:") if parent.startswith("new:") else parent
        uses = []
        for u in a["uses_node_ids"]:
            r = norm_ref(u, g, add_ids)
            if r is None:
                dropped.append(f"addition {a['id']}: uses {u} (not in graph)")
            elif r not in uses:
                uses.append(r.removeprefix("new:") if r.startswith("new:") else r)
        a["uses_node_ids"] = uses
        additions.append(a)
    return {**scope, "seeds": seeds, "additions": additions,
            "excluded": [e for e in scope["excluded"] if e["node_id"] in g.nodes]}, dropped


def validate_plan(plan: dict, g, add_ids: set[str], impact_files: set[str]) -> tuple[dict, list[str], list[dict]]:
    dropped, warnings = [], []
    files_in_graph = {n.file for n in g.nodes.values() if n.kind == "file"}
    for st in plan["steps"]:
        ok_nodes = []
        for nid in st["node_ids"]:
            r = norm_ref(nid, g, add_ids)
            if r:
                ok_nodes.append(r)
            else:
                dropped.append(f"step {st['n']}: node {nid}")
        st["node_ids"] = ok_nodes
        ok_files = []
        for f in st["files"]:
            if f in files_in_graph:
                ok_files.append(f)
                if f not in impact_files:
                    warnings.append({"step": st["n"], "file": f,
                                     "warning": "edits a file outside the impact analysis"})
            else:
                st["new_files"].append(f) if f.endswith((".java", ".sql", ".yml", ".properties")) else dropped.append(f"step {st['n']}: file {f}")
        st["files"] = ok_files
    for r in plan["risks"]:
        r["node_ids"] = [x for x in (norm_ref(n, g, add_ids) for n in r["node_ids"]) if x]
    return plan, dropped, warnings


def subject_class(g, ref: str, add_parents: dict[str, str]) -> str | None:
    """Production class a test target lives in (for a planned addition: its parent class)."""
    seen = set()
    while ref and ref not in seen:
        seen.add(ref)
        if ref.startswith("new:"):
            ref = add_parents.get(ref[4:], "")
            ref = ref if ref in g.nodes else (f"new:{ref}" if ref else "")
            continue
        n = g.nodes.get(ref)
        if n is None:
            return None
        if n.kind == "class":
            return ref
        ref = g.parent(ref) or ""
    return None


def existing_test_class(g, cls: str | None) -> str | None:
    """The existing test class that already tests `cls` (unit tests preferred, then by method count)."""
    if not cls:
        return None
    cands = [e.src for e in g.inc.get(cls, []) if e.kind == "TESTS" and g.nodes[e.src].kind == "test"]
    rank = {"unit": 0, "web-slice": 1, "data-slice": 2, "integration": 3}
    cands.sort(key=lambda t: (rank.get(g.nodes[t].attrs.get("test_type"), 9),
                              not g.nodes[t].name.startswith(g.nodes[cls].name), -len(g.children(t))))
    return cands[0] if cands else None


def duplicate_test_files(g, plan: dict) -> list[dict]:
    """Plan steps that create FooBarTest.java when FooTest already exists for the same class."""
    tests = [n for n in g.nodes.values() if n.kind == "test"]
    out = []
    for st in plan["steps"]:
        for f in st["new_files"]:
            if "/src/test/" not in f:
                continue
            name = f.rsplit("/", 1)[-1].removesuffix(".java")
            for t in tests:
                subject = _re.sub(r"(Test|Tests|IT|IntegrationTest)$", "", t.name)
                if subject and name != t.name and name.startswith(subject) and t.module and f.startswith(t.module + "/"):
                    out.append({"step": st["n"], "file": f, "existing": t.id,
                                "warning": f"creates a new test class; extend the existing {t.name} instead"})
                    break
    return out


def validate_testplan(tp: dict, g, add_ids: set[str], add_parents: dict[str, str] | None = None) -> tuple[dict, list[str]]:
    dropped = []
    add_parents = add_parents or {}
    redirected = []
    for c in tp["cases"]:
        t = norm_ref(c["target"], g, add_ids) if c["target"] else None
        if t is None:
            dropped.append(f"case {c['id']}: target {c['target']}")
        c["target"] = t or ""
        if c["test_class_exists"] and c["test_class"] not in g.nodes:
            c["test_class_exists"] = False
        if c["follows_pattern_of"] and c["follows_pattern_of"] not in g.nodes:
            c["follows_pattern_of"] = ""
        if not c["test_class_exists"] and c["target"]:
            existing = existing_test_class(g, subject_class(g, c["target"], add_parents))
            if existing:
                redirected.append({"case": c["id"], "from": c["test_class"], "to": existing})
                c["redirected_from"] = c["test_class"]
                c["test_class"], c["test_class_exists"] = existing, True
    tp["redirected"] = redirected
    keep = [r for r in tp["rerun"] if r in g.nodes and g.nodes[r].kind == "test_method"]
    dropped += [f"rerun {r}" for r in tp["rerun"] if r not in keep]
    tp["rerun"] = keep
    return tp, dropped
