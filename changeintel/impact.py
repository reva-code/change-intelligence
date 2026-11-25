"""Deterministic change-impact analysis over the code graph.

Given seed nodes ("this will change, in this way"), walk the graph along edges that carry
change outward, multiplying a per-edge weight at each hop. Every impacted node keeps the best
path that reached it, so each result can be explained as a chain of concrete relationships.
"""
from __future__ import annotations

import heapq
from collections import defaultdict
from dataclasses import dataclass

from .store import Graph

# edge kind -> (direction, weight). "in": if the edge's dst changes, its src is impacted.
# "out": if the src changes, the dst is impacted.
PROPAGATION: dict[str, tuple[str, float]] = {
    "CALLS": ("in", 0.85),
    "RETURNS": ("in", 0.75),   # a DTO/entity changes -> methods returning it change shape
    "ACCEPTS": ("in", 0.7),
    "HTTP_CALLS": ("in", 0.8),
    "INJECTS": ("in", 0.45),
    "EXTENDS": ("in", 0.8),
    "IMPLEMENTS": ("in", 0.75),
    "USES_TYPE": ("in", 0.4),
    "PERSISTS": ("in", 0.7),
    "RELATES_TO": ("in", 0.35),
    "MAPS_TO": ("out", 0.9),
    "EXPOSES": ("out", 1.0),
    "PUBLISHES": ("out", 0.75),
    "LISTENS_TO": ("in", 0.6),
    "DELIVERED_TO": ("out", 0.6),
    "INTEGRATES_WITH": ("out", 0.5),
}
# How hard the seed itself pushes on its dependents.
CHANGE_STRENGTH = {"signature": 1.0, "remove": 1.0, "schema": 1.0, "behavior": 0.9, "modify": 0.9, "add": 0.55}
# Signature/removal changes break callers at compile time: callers are hit harder.
SIGNATURE_BOOST = {"CALLS": 1.0, "EXTENDS": 1.0, "IMPLEMENTS": 1.0}

MIN_SCORE = 0.12
MAX_DEPTH = 6
NO_PROPAGATE_KINDS = {"test", "test_method", "commit", "ticket", "dependency", "repository", "module", "ci"}


def level(score: float) -> str:
    return "HIGH" if score >= 0.7 else "MEDIUM" if score >= 0.4 else "LOW"


@dataclass
class Seed:
    node_id: str
    change: str = "modify"          # modify | behavior | signature | add | remove | schema
    reason: str = ""


def _edge_dict(e, reverse: bool) -> dict:
    return {"src": e.src, "dst": e.dst, "kind": e.kind, "derivation": e.derivation,
            "confidence": e.confidence, "traversed": "backward" if reverse else "forward"}


def analyze(g: Graph, seeds: list[Seed]) -> dict:
    best: dict[str, float] = {}
    via: dict[str, tuple[str, dict] | None] = {}
    seed_of: dict[str, str] = {}
    depth: dict[str, int] = {}
    heap: list[tuple[float, int, str]] = []
    tick = 0
    for s in seeds:
        if s.node_id not in g.nodes:
            continue
        strength = CHANGE_STRENGTH.get(s.change, 0.9)
        if strength > best.get(s.node_id, 0):
            best[s.node_id], via[s.node_id], seed_of[s.node_id], depth[s.node_id] = 1.0, None, s.node_id, 0
            heapq.heappush(heap, (-strength, tick, s.node_id))
            tick += 1
    seed_change = {s.node_id: s.change for s in seeds}
    while heap:
        neg, _, nid = heapq.heappop(heap)
        push = -neg
        if depth[nid] >= MAX_DEPTH:
            continue
        node = g.nodes[nid]
        if node.kind in NO_PROPAGATE_KINDS and depth[nid] > 0:
            continue
        sc = seed_change.get(seed_of[nid], "modify")
        candidates = []
        for e in g.inc.get(nid, []):
            rule = PROPAGATION.get(e.kind)
            if rule and rule[0] == "in":
                candidates.append((e.src, e, True, rule[1]))
        for e in g.out.get(nid, []):
            rule = PROPAGATION.get(e.kind)
            if rule and rule[0] == "out":
                candidates.append((e.dst, e, False, rule[1]))
        for other, e, reverse, w in candidates:
            if g.nodes[other].kind in ("test", "test_method"):
                continue  # tests are collected separately, not as impacted production code
            if depth[nid] == 0 and sc in ("signature", "remove") and e.kind in SIGNATURE_BOOST:
                w = 1.0
            score = push * w * (0.5 + 0.5 * e.confidence)
            if score < MIN_SCORE or score <= best.get(other, 0):
                continue
            best[other] = score
            via[other] = (nid, _edge_dict(e, reverse))
            seed_of[other] = seed_of[nid]
            depth[other] = depth[nid] + 1
            heapq.heappush(heap, (-score, tick, other))
            tick += 1

    def path_to(nid: str) -> list[dict]:
        out = []
        while via.get(nid):
            prev, e = via[nid]
            out.append(e)
            nid = prev
        return list(reversed(out))

    impacted = []
    for nid, score in best.items():
        n = g.nodes[nid]
        is_seed = via[nid] is None
        impacted.append({
            "id": nid, "kind": n.kind, "name": n.name, "module": n.module, "file": n.file,
            "line": n.line_start, "score": round(score, 3), "level": "HIGH" if is_seed else level(score),
            "depth": depth[nid], "seed": seed_of[nid], "is_seed": is_seed,
            "change": seed_change.get(nid) if is_seed else "impacted",
            "path": path_to(nid), "explanation": explain(g, nid, path_to(nid), seed_change.get(nid)),
        })
    impacted.sort(key=lambda x: (-x["score"], x["depth"], x["name"]))
    return summarize(g, impacted, seeds)


VERB = {
    ("CALLS", "backward"): "calls", ("RETURNS", "backward"): "returns", ("ACCEPTS", "backward"): "accepts", ("HTTP_CALLS", "backward"): "calls over HTTP",
    ("INJECTS", "backward"): "injects", ("EXTENDS", "backward"): "extends", ("IMPLEMENTS", "backward"): "implements",
    ("USES_TYPE", "backward"): "uses the type", ("PERSISTS", "backward"): "persists",
    ("RELATES_TO", "backward"): "has a JPA relation to", ("MAPS_TO", "forward"): "is stored in table",
    ("EXPOSES", "forward"): "is served by", ("PUBLISHES", "forward"): "publishes",
    ("LISTENS_TO", "backward"): "listens to", ("DELIVERED_TO", "forward"): "is delivered to",
    ("INTEGRATES_WITH", "forward"): "integrates with",
}


def _short(g: Graph, nid: str) -> str:
    n = g.nodes[nid]
    return n.name if n.kind != "method" else n.name.split("(")[0] + "()"


def explain(g: Graph, nid: str, path: list[dict], seed_change: str | None) -> str:
    if not path:
        return f"Directly changed ({seed_change or 'modify'})."
    parts = [f"{_short(g, e['src'])} {VERB.get((e['kind'], e['traversed']), e['kind'].lower())} {_short(g, e['dst'])}"
             for e in path]
    derivs = sorted({e["derivation"] for e in path})
    return "; ".join(parts) + f". (evidence: {', '.join(derivs)})"


def component_of(g: Graph, nid: str) -> str:
    """Group methods under their class; everything else is its own component."""
    n = g.nodes[nid]
    if n.kind in ("method",):
        p = g.parent(nid)
        if p and g.nodes[p].kind == "class":
            return p
    return nid


def summarize(g: Graph, impacted: list[dict], seeds: list[Seed]) -> dict:
    by_id = {i["id"]: i for i in impacted}
    components: dict[str, dict] = {}
    for i in impacted:
        cid = component_of(g, i["id"])
        c = components.get(cid)
        if c is None:
            n = g.nodes[cid]
            c = components[cid] = {"id": cid, "kind": n.kind, "name": n.name, "module": n.module, "file": n.file,
                                   "stereotype": n.attrs.get("stereotype"), "score": 0, "level": "LOW",
                                   "members": [], "explanation": None, "is_seed": False}
        c["members"].append(i["id"])
        if i["score"] > c["score"] or i["is_seed"]:
            c["score"] = max(c["score"], i["score"])
            c["explanation"] = i["explanation"]
        c["is_seed"] = c["is_seed"] or i["is_seed"]
        c["level"] = "HIGH" if c["is_seed"] else level(c["score"])
    comps = sorted(components.values(), key=lambda c: (-c["score"], c["name"]))

    seed_modules = {g.nodes[s.node_id].module for s in seeds if s.node_id in g.nodes}
    modules = defaultdict(lambda: {"score": 0.0, "count": 0})
    for i in impacted:
        if i["module"]:
            modules[i["module"]]["score"] = max(modules[i["module"]]["score"], i["score"])
            modules[i["module"]]["count"] += 1
    services = [{"module": m, "score": round(v["score"], 3), "level": level(v["score"]) if m not in seed_modules else "HIGH",
                 "impacted_nodes": v["count"], "cross_service": m not in seed_modules,
                 "id": f"module:{m}"} for m, v in sorted(modules.items(), key=lambda kv: -kv[1]["score"])]

    pick = lambda kind: [i for i in impacted if i["kind"] == kind]
    files = sorted({i["file"] for i in impacted if i["file"] and i["kind"] in ("class", "method")})
    tests = tests_for(g, impacted, seeds)
    contract = [{"src": e.src, "dst": e.dst, "path": e.attrs.get("path"), "config_key": e.attrs.get("config_key")}
                for e in g.edges.values() if e.kind == "HTTP_CALLS" and e.attrs.get("unmatched")
                and (g.nodes[e.src].module in modules or g.nodes[e.dst].module in modules or e.dst.removeprefix("module:") in modules)]
    return {
        "seeds": [s.__dict__ for s in seeds],
        "impacted": impacted,
        "components": comps,
        "services": services,
        "endpoints": pick("endpoint"),
        "tables": pick("table"),
        "events": pick("event"),
        "externals": pick("external"),
        "files": files,
        "tests": tests,
        "contract_warnings": contract,
        "counts": {
            "impacted_nodes": len(impacted), "components": len(comps),
            "high": sum(1 for c in comps if c["level"] == "HIGH"),
            "medium": sum(1 for c in comps if c["level"] == "MEDIUM"),
            "low": sum(1 for c in comps if c["level"] == "LOW"),
            "files": len(files), "services": len(services),
            "cross_service": sum(1 for s in services if s["cross_service"]),
            "endpoints": len(pick("endpoint")), "tables": len(pick("table")),
            "tests_to_update": len(tests["update"]), "tests_to_rerun": len(tests["rerun"]),
            "missing_tests": len(tests["missing"]),
            "missing_tests_p1": sum(1 for m in tests["missing"] if m["priority"] == "P1"),
        },
    }


def coverage(g: Graph, nid: str) -> dict:
    """How is this production node exercised by tests?"""
    n = g.nodes[nid]
    direct = [e.src for e in g.inc.get(nid, []) if e.kind == "TESTS"]
    if direct:
        return {"status": "direct", "tests": sorted(set(direct))}
    if n.kind == "method":
        for e in g.out.get(nid, []):  # tested through the endpoint it serves
            if e.kind == "EXPOSES":
                t = [x.src for x in g.inc.get(e.dst, []) if x.kind == "TESTS"]
                if t:
                    return {"status": "via-endpoint", "tests": sorted(set(t))}
        # a tested caller exercises it transitively (one hop)
        for e in g.inc.get(nid, []):
            if e.kind == "CALLS":
                t = [x.src for x in g.inc.get(e.src, []) if x.kind == "TESTS"]
                if t:
                    return {"status": "indirect", "tests": sorted(set(t)), "via": e.src}
        owner = g.parent(nid)
        if owner:
            mocked = [e.src for e in g.inc.get(owner, []) if e.kind == "MOCKS"]
            if mocked:
                return {"status": "mocked-only", "tests": sorted(set(mocked))}
    return {"status": "none", "tests": []}


def _testable(g: Graph, nid: str) -> bool:
    n = g.nodes[nid]
    if n.kind != "method" or n.attrs.get("generated") or n.attrs.get("accessor"):
        return False
    if n.attrs.get("method") in ("<init>", "toString", "equals", "hashCode", "main"):
        return False
    owner = g.parent(nid)
    stereo = g.nodes[owner].attrs.get("stereotype") if owner else None
    return stereo not in ("dto", "entity", "model", "config", "exception", "application")


def tests_for(g: Graph, impacted: list[dict], seeds: list[Seed]) -> dict:
    seed_ids = {s.node_id for s in seeds}
    seed_changes = {s.node_id: s.change for s in seeds}
    update, rerun, missing, seen_missing = {}, {}, [], set()
    by_id = {i["id"]: i for i in impacted}
    for i in impacted:
        nid = i["id"]
        targets = [nid]
        for e in g.out.get(nid, []):
            if e.kind == "EXPOSES":
                targets.append(e.dst)
        for t in targets:
            for e in g.inc.get(t, []):
                if e.kind != "TESTS" or g.nodes[e.src].kind != "test_method":
                    continue
                rec = {"id": e.src, "name": g.nodes[e.src].name, "file": g.nodes[e.src].file,
                       "line": g.nodes[e.src].line_start, "covers": t, "derivation": e.derivation,
                       "test_class": g.parent(e.src),
                       "test_type": g.nodes[g.parent(e.src)].attrs.get("test_type") if g.parent(e.src) else None}
                if nid in seed_ids:
                    rec["why"] = f"directly exercises {g.nodes[t].name}, which this change modifies"
                    update[e.src] = rec
                elif e.src not in update:
                    rec["why"] = f"exercises {g.nodes[t].name} (impact {i['level']})"
                    rerun.setdefault(e.src, rec)
        # tests that mock a class whose contract changes need their stubs revisited
        if nid in seed_ids and seed_changes.get(nid) in ("signature", "remove"):
            owner = component_of(g, nid)
            for e in g.inc.get(owner, []):
                if e.kind == "MOCKS":
                    for tm in g.children(e.src):
                        if g.nodes[tm].kind == "test_method":
                            update.setdefault(tm, {"id": tm, "name": g.nodes[tm].name, "file": g.nodes[tm].file,
                                                   "line": g.nodes[tm].line_start, "covers": owner, "derivation": "mock",
                                                   "test_class": e.src,
                                                   "test_type": g.nodes[e.src].attrs.get("test_type"),
                                                   "why": f"mocks {g.nodes[owner].name}, whose signature changes"})
        # a changed class puts all of its own methods in scope for the test-gap check
        check = [nid]
        if i["is_seed"] and g.nodes[nid].kind == "class":
            check += [m for m in g.children(nid) if g.nodes[m].kind == "method"
                      and g.nodes[m].attrs.get("visibility") in ("public", "package", "protected")]
        for mid in check:
            if mid in seen_missing or not _testable(g, mid) or not (i["score"] >= 0.4 or i["is_seed"]):
                continue
            cov = coverage(g, mid)
            if cov["status"] in ("none", "mocked-only"):
                seen_missing.add(mid)
                own = by_id.get(mid)  # the method's own impact record (absent: only its class changes)
                score = 1.0 if own and own["is_seed"] else (own["score"] if own else 0.0)
                priority = "P1" if score >= 0.75 else "P2" if score >= 0.5 else "P3"
                missing.append({"id": mid, "name": g.nodes[mid].name, "file": g.nodes[mid].file,
                                "line": g.nodes[mid].line_start, "level": own["level"] if own else "LOW",
                                "coverage": cov["status"], "mocked_in": cov["tests"], "priority": priority,
                                "score": round(score, 3), "class": g.parent(mid),
                                "why": ("changed directly" if own and own["is_seed"] else
                                        own["explanation"] if own else "its class changes; not itself on an impact path")})
    for k in update:
        rerun.pop(k, None)
    missing.sort(key=lambda m: (m["priority"], -m["score"], m["coverage"] != "none", m["name"]))
    groups: dict[str, dict] = {}
    for m in missing:
        cid = m["class"] or m["id"]
        grp = groups.setdefault(cid, {"class": cid, "name": g.nodes[cid].name if cid in g.nodes else cid,
                                      "file": m["file"], "priority": m["priority"], "methods": [], "mocked_in": set()})
        grp["methods"].append({"id": m["id"], "name": m["name"].split(".", 1)[-1], "priority": m["priority"],
                               "coverage": m["coverage"]})
        grp["priority"] = min(grp["priority"], m["priority"])
        grp["mocked_in"].update(m["mocked_in"])
    missing_groups = sorted(({**v, "mocked_in": sorted(v["mocked_in"])} for v in groups.values()),
                            key=lambda v: (v["priority"], -len(v["methods"])))
    return {"update": sorted(update.values(), key=lambda r: r["name"]),
            "rerun": sorted(rerun.values(), key=lambda r: r["name"]),
            "missing": missing, "missing_groups": missing_groups}
