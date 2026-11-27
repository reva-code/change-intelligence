"""Schemas and validators for what the agent records (requirements, scope, plan, test plan).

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



# ── 2. scope / seed selection ─────────────────────────────────────────
SCOPE_SCHEMA = S(
    seeds=CAP(S(node_id=STR, change=ENUM("modify", "behavior", "signature", "add", "remove", "schema"),
                reason=TXT(200), requirement_ids=ARR(STR)), 15),
    additions=CAP(S(id=STR, kind=ENUM("method", "endpoint", "field", "class", "enum_constant", "config", "migration"),
                    name=STR, parent_node_id=STR, signature=TXT(200), reason=TXT(200), requirement_ids=ARR(STR),
                    uses_node_ids=ARR(STR)), 20),
    excluded=CAP(S(node_id=STR, reason=TXT(160)), 8),
)



# ── 3. implementation plan ────────────────────────────────────────────
PLAN_SCHEMA = S(
    approach=TXT(500),
    steps=CAP(S(n=INT, title=TXT(90), description=TXT(600), node_ids=ARR(STR), files=ARR(STR), new_files=ARR(STR),
                new_endpoints=ARR(STR), requirement_ids=ARR(STR), depends_on=ARR(INT), verification=TXT(200)), 14),
    risks=CAP(S(risk=TXT(240), severity=ENUM("high", "medium", "low"), mitigation=TXT(240), node_ids=ARR(STR)), 8),
    out_of_scope=CAP(TXT(160), 6),
    questions_for_reviewer=CAP(TXT(240), 6),
)




# ── 4. test plan ──────────────────────────────────────────────────────
TESTPLAN_SCHEMA = S(
    strategy=TXT(400),
    cases=CAP(S(id=STR, level=ENUM("unit", "integration", "api", "regression"), title=TXT(100), target=STR,
                test_class=STR, test_class_exists=BOOL, follows_pattern_of=STR, given=TXT(160), when=TXT(120), then=TXT(160),
                requirement_ids=ARR(STR), edge_case=BOOL), 25),
    rerun=CAP(STR, 40),
    not_covered=CAP(S(what=TXT(160), why=TXT(160)), 6),
)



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
