"""Deterministic retrieval: find graph nodes relevant to a set of terms and pack compact context
(signatures, relationships, bounded source snippets) for the LLM stages."""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from pathlib import Path

from .store import Graph

SEARCH_KINDS = {"class", "method", "endpoint", "table", "event", "config", "module", "external"}
KIND_WEIGHT = {"class": 1.0, "endpoint": 1.0, "method": 0.8, "table": 0.7, "event": 0.7, "module": 0.6,
               "config": 0.5, "external": 0.6}
STEREO_BOOST = {"service": 1.3, "controller": 1.25, "entity": 1.2, "repository": 1.1, "client": 1.15,
                "enum": 1.15, "dto": 1.0, "mapper": 0.9, "config": 0.7, "exception": 0.8}
STOP = {"the", "a", "an", "to", "of", "and", "or", "for", "in", "on", "with", "be", "is", "it", "as", "at", "by",
        "should", "must", "can", "when", "that", "this", "from", "into", "user", "users", "we", "our", "will",
        "get", "set", "new", "add", "support", "allow", "api", "tmf", "v4", "management", "service", "dto", "impl"}


def tokens(s: str) -> list[str]:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s or "")
    return [t for t in re.findall(r"[a-z][a-z0-9]+", s.lower()) if t not in STOP and len(t) > 2]


def _stem(t: str) -> str:
    for suf in ("ing", "ed", "es", "s"):
        if t.endswith(suf) and len(t) - len(suf) >= 4:
            return t[: -len(suf)]
    return t


def node_text(g: Graph, nid: str) -> list[str]:
    n = g.nodes[nid]
    parts = [n.name]
    a = n.attrs
    if n.kind == "endpoint":
        parts.append(a.get("path", ""))
    if a.get("enum_constants"):
        parts.extend(a["enum_constants"])
    if n.kind == "module":
        parts += [a.get("description") or "", a.get("tmf_api") or "", a.get("app_name") or ""]
    if n.file and n.kind in ("class",):
        parts.append(Path(n.file).parent.name)
    return [_stem(t) for t in tokens(" ".join(parts))]


class Index:
    def __init__(self, g: Graph):
        self.g = g
        self.docs: dict[str, Counter] = {}
        df: Counter = Counter()
        for nid, n in g.nodes.items():
            if n.kind not in SEARCH_KINDS or n.attrs.get("generated"):
                continue
            c = Counter(node_text(g, nid))
            if c:
                self.docs[nid] = c
                df.update(c.keys())
        N = max(len(self.docs), 1)
        self.idf = {t: math.log(1 + N / (1 + d)) for t, d in df.items()}

    def search(self, terms: list[str], limit: int = 40, kinds: set[str] | None = None) -> list[dict]:
        q = Counter(_stem(t) for term in terms for t in tokens(term))
        if not q:
            return []
        scored = []
        for nid, doc in self.docs.items():
            n = self.g.nodes[nid]
            if kinds and n.kind not in kinds:
                continue
            hits = {t: self.idf.get(t, 0) * w for t, w in q.items() if t in doc}
            if not hits:
                continue
            s = sum(hits.values()) * KIND_WEIGHT.get(n.kind, 0.5) * STEREO_BOOST.get(n.attrs.get("stereotype"), 1.0)
            if n.module and self.g.nodes.get(f"module:{n.module}", None) is not None \
                    and self.g.nodes[f"module:{n.module}"].attrs.get("status") != "built":
                s *= 0.5  # code that is not part of the reactor build
            scored.append({"id": nid, "kind": n.kind, "name": n.name, "module": n.module, "score": round(s, 3),
                           "matched": sorted(hits)})
        scored.sort(key=lambda x: -x["score"])
        return scored[:limit]


def neighborhood(g: Graph, nid: str, limit: int = 12) -> dict:
    keep = {"CALLS", "INJECTS", "HTTP_CALLS", "EXPOSES", "PERSISTS", "MAPS_TO", "PUBLISHES", "TESTS", "MOCKS",
            "RETURNS", "ACCEPTS", "EXTENDS", "IMPLEMENTS"}
    out = defaultdict(list)
    for e in g.out.get(nid, []):
        if e.kind in keep:
            out[f"→{e.kind}"].append(g.nodes[e.dst].name)
    for e in g.inc.get(nid, []):
        if e.kind in keep:
            out[f"←{e.kind}"].append(g.nodes[e.src].name)
    return {k: sorted(set(v))[:limit] for k, v in out.items()}


def class_outline(g: Graph, cid: str, max_methods: int = 40) -> dict:
    n = g.nodes[cid]
    methods = [g.nodes[m] for m in g.children(cid) if g.nodes[m].kind in ("method", "test_method")]
    return {
        "id": cid, "name": n.name, "module": n.module, "file": n.file, "stereotype": n.attrs.get("stereotype"),
        "type": n.attrs.get("type"), "annotations": n.attrs.get("annotations"),
        "enum_constants": n.attrs.get("enum_constants"),
        "methods": [{"id": m.id, "sig": f"{m.attrs.get('visibility')} {m.attrs.get('returns') or ''} "
                                        f"{m.attrs.get('method')}({m.attrs.get('params')})".strip(),
                     "line": m.line_start, "complexity": m.attrs.get("complexity")}
                    for m in methods if not m.attrs.get("accessor")][:max_methods],
        "relations": neighborhood(g, cid),
    }


def snippet(repo_root: Path, file: str, start: int, end: int, max_lines: int = 80) -> str:
    try:
        lines = (repo_root / file).read_text(errors="replace").splitlines()
    except OSError:
        return ""
    end = min(end, start + max_lines - 1, len(lines))
    return "\n".join(f"{i:4} {lines[i - 1]}" for i in range(max(start, 1), end + 1))


def class_source(repo_root: Path, g: Graph, cid: str, max_lines: int = 160) -> str:
    n = g.nodes[cid]
    if not n.file or n.line_start is None:
        return ""
    return snippet(repo_root, n.file, n.line_start, n.line_end or n.line_start, max_lines)


def endpoint_catalog(g: Graph) -> dict[str, list[str]]:
    """Every endpoint id per built service, so new code can depend on another service's API by id."""
    out: dict[str, list[str]] = {}
    for n in g.nodes.values():
        if n.kind == "endpoint" and g.nodes.get(f"module:{n.module}") is not None \
                and g.nodes[f"module:{n.module}"].attrs.get("status") == "built":
            out.setdefault(n.module, []).append(n.id)
    return {k: sorted(v) for k, v in sorted(out.items())}


def domain_glossary(g: Graph) -> dict:
    """Deterministic orientation for the LLM: services, entities, state enums."""
    services = []
    for n in g.nodes.values():
        if n.kind == "module" and n.attrs.get("status") == "built":
            services.append({"module": n.name, "tmf_api": n.attrs.get("tmf_api"), "team": n.attrs.get("team"),
                             "port": n.attrs.get("port"), "endpoints": n.attrs.get("endpoints")})
    entities = sorted({f"{n.module}:{n.name}" for n in g.nodes.values()
                       if n.kind == "class" and n.attrs.get("stereotype") == "entity"})
    enums = {f"{n.module}:{n.name}": n.attrs.get("enum_constants") for n in g.nodes.values()
             if n.kind == "class" and n.attrs.get("type") == "enum" and n.attrs.get("enum_constants")
             and not n.attrs.get("generated") and re.search(r"Status|State|Type", n.name)}
    return {"services": services, "entities": entities[:80], "state_enums": enums}
