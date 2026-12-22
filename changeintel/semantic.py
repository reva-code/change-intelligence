"""Semantic search: find things by meaning, not by exact words, across what Change Intelligence and Backstage know.

Every searchable thing becomes a `Doc` with a citation ref (what the AI Assistant cites) and a link:

  code:<graph id>                      a class, method, endpoint, table, event, module... of subscription-engine
  run:<run id>                         a ticket analysis run
  catalog:<kind>:<namespace>/<name>    a Backstage catalog entity (service, API, system, team, repository...)
  doc:<namespace>/<kind>/<name>/<loc>  a section of an entity's TechDocs

Texts are turned into vectors by a small open embedding model that runs on this Mac (fastembed, BAAI/bge-small-en-v1.5,
no API key), so search stays free and off the Claude subscription. Vectors are cached by text, so a refresh only
embeds what changed. The catalog and TechDocs are read from Backstage with a static token (CI_BACKSTAGE_TOKEN, or
~/.ax-demo-secrets/backstage-engine.env); without one those two sources are skipped.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Protocol

import httpx
import numpy as np

from .store import Graph

log = logging.getLogger(__name__)

MODEL = os.environ.get("CI_EMBED_MODEL", "BAAI/bge-small-en-v1.5")
CODE_KINDS = {"module", "class", "method", "endpoint", "table", "event", "config", "external", "test"}
CATALOG_KINDS = ("component", "api", "system", "resource", "group", "domain")
SOURCES = ("code", "run", "catalog", "doc")
MAX_TEXT = 1500                  # characters embedded per doc (the model reads ~512 tokens)


@dataclass
class Doc:
    ref: str
    source: str                  # code | run | catalog | doc
    kind: str                    # class, method, component, api, section, run...
    title: str
    text: str
    url: str | None = None
    meta: dict = field(default_factory=dict)

    def key(self) -> str:
        return hashlib.sha1(f"{MODEL}\n{self.text}".encode()).hexdigest()


# ── embedding ─────────────────────────────────────────────────────────
class Embedder(Protocol):
    def embed(self, texts: list[str]) -> np.ndarray: ...
    def embed_query(self, text: str) -> np.ndarray: ...


class FastEmbedder:
    """The local model, loaded on first use (~65 MB, downloaded once into data/models)."""

    def __init__(self, cache_dir: Path, model: str = MODEL):
        self.cache_dir, self.model, self._m, self._lock = cache_dir, model, None, threading.Lock()

    def _model(self):
        with self._lock:
            if self._m is None:
                from fastembed import TextEmbedding
                self._m = TextEmbedding(self.model, cache_dir=str(self.cache_dir))
            return self._m

    def embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        return _normalise(np.array(list(self._model().embed(texts, batch_size=64)), dtype=np.float32))

    def embed_query(self, text: str) -> np.ndarray:
        return _normalise(np.array(list(self._model().query_embed([text])), dtype=np.float32))[0]


def _normalise(m: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(m, axis=-1, keepdims=True)
    return m / np.where(n == 0, 1, n)


# ── the sources ───────────────────────────────────────────────────────
def _clip(s: str) -> str:
    s = " ".join((s or "").split())
    return s[:MAX_TEXT]


def code_docs(g: Graph, blob: Callable[[str, int | None], str | None], repo_url: str = "", branch: str = "main") -> list[Doc]:
    """The code graph: one doc per class, method, endpoint, table, event, module, config value, external system and
    test class. Files, packages, commits and dependencies are left out (they are found through these)."""
    out = []
    for nid, n in g.nodes.items():
        if n.kind not in CODE_KINDS:
            continue
        a = n.attrs or {}
        parts = [n.kind, n.name]
        if n.module:
            parts.append(f"in {n.module}")
        for k in ("stereotype", "fqn", "description", "tmf_api", "team", "entity", "publisher", "detected_by",
                  "returns", "signature", "doc", "javadoc", "http_method", "path"):
            v = a.get(k)
            if v and v != "N/A":
                parts.append(f"{k}: {v}")
        if n.kind == "method" and "." in n.name:
            parts.append(f"method {n.name.split('(')[0].split('.')[-1]} of class {n.name.split('.')[0]}")
        if n.file:
            parts.append(f"file {n.file}")
        url = blob(n.file, n.line_start) if n.file else None
        if n.kind == "table" and not url:              # a table has no file of its own: link its JPA entity class
            ent = g.nodes.get(f"class:{n.module}/{a.get('entity')}") if a.get("entity") else None
            if ent is not None and ent.file:
                url = blob(ent.file, ent.line_start)
        if n.kind == "module" and repo_url:
            url = f"{repo_url}/tree/{branch}/{n.name}"
        out.append(Doc(ref=f"code:{nid}", source="code", kind=n.kind, title=n.name, text=_clip(". ".join(parts)),
                       url=url, meta={"module": n.module, "file": n.file, "line": n.line_start}))
    return out


def run_docs(store, limit: int = 200) -> list[Doc]:
    """Ticket analysis runs: the ticket, the outcome and the plan, in words."""
    out = []
    for r in store.list_runs(limit):
        full = store.get_run(r["id"]) or r
        parts = [f"Change Intelligence analysis run for Azure DevOps work item #{r['ticket_id']}: {r.get('title') or ''}",
                 f"state {r.get('state')}"]
        for k in ("analysis_summary", "requirements", "plan"):
            v = full.get(k)
            if v:
                parts.append(f"{k.replace('_', ' ')}: {_flatten(v)}")
        out.append(Doc(ref=f"run:{r['id']}", source="run", kind="run", title=f"#{r['ticket_id']} {r.get('title') or ''}".strip(),
                       text=_clip(". ".join(parts)), url=f"/change-intel?run={r['id']}",
                       meta={"ticket": r["ticket_id"], "state": r.get("state"), "created_at": r.get("created_at")}))
    return out


def _flatten(v, depth: int = 0) -> str:
    if depth > 3:
        return ""
    if isinstance(v, dict):
        return "; ".join(f"{k}: {_flatten(x, depth + 1)}" for k, x in v.items() if x not in (None, "", [], {}))
    if isinstance(v, list):
        return ", ".join(_flatten(x, depth + 1) for x in v[:30])
    return str(v)


TECHDOCS_DIR = "~/Desktop/ax-backstage/node_modules/@backstage/plugin-techdocs-backend/static/docs"


class Backstage:
    """Reads the catalog from the Backstage backend with a static token that may only read the catalog, and the
    TechDocs search indexes from the folder Backstage's local TechDocs publisher writes them to (CI_TECHDOCS_DIR).
    Backstage does not let a restricted token be passed on, and the TechDocs API asks the catalog on the caller's
    behalf, so reading the files is what keeps the token read-only."""

    def __init__(self, url: str | None = None, token: str | None = None, transport: httpx.BaseTransport | None = None,
                 techdocs_dir: str | Path | None = None):
        self.url = (url or os.environ.get("CI_BACKSTAGE_URL", "http://127.0.0.1:7007")).rstrip("/")
        self.token = token if token is not None else backstage_token()
        self.transport = transport
        self.techdocs_dir = Path(techdocs_dir or os.environ.get("CI_TECHDOCS_DIR") or TECHDOCS_DIR).expanduser()

    @property
    def enabled(self) -> bool:
        return bool(self.token)

    def _get(self, path: str, **params):
        with httpx.Client(transport=self.transport, timeout=30) as c:
            r = c.get(f"{self.url}{path}", params=params, headers={"authorization": f"Bearer {self.token}"})
            r.raise_for_status()
            return r.json()

    def entities(self) -> list[dict]:
        items, cursor = [], None
        while True:
            params = {"filter": [f"kind={k}" for k in CATALOG_KINDS], "limit": 500}
            if cursor:
                params = {"cursor": cursor, "limit": 500}
            page = self._get("/api/catalog/entities/by-query", **params)
            items += page.get("items", [])
            cursor = (page.get("pageInfo") or {}).get("nextCursor")
            if not cursor:
                return items

    def techdocs_index(self, ns: str, kind: str, name: str) -> list[dict]:
        f = self.techdocs_dir / ns.lower() / kind.lower() / name.lower() / "search" / "search_index.json"
        try:
            return json.loads(f.read_text()).get("docs", [])
        except (OSError, ValueError):
            return []                       # not built yet: TechDocs builds a site the first time someone opens it

    def entity(self, kind: str, ns: str, name: str) -> dict | None:
        """One catalog entity, or None if there is no such entity."""
        try:
            return self._get(f"/api/catalog/entities/by-name/{kind}/{ns}/{name}")
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return None
            raise


def backstage_token() -> str | None:
    tok = os.environ.get("CI_BACKSTAGE_TOKEN")
    if tok:
        return tok
    p = Path(os.environ.get("CI_BACKSTAGE_ENV_FILE", "~/.ax-demo-secrets/backstage-engine.env")).expanduser()
    try:
        for line in p.read_text().splitlines():
            if line.startswith("CI_BACKSTAGE_TOKEN="):
                return line.split("=", 1)[1].strip().strip("'\"") or None
    except OSError:
        pass
    return None


ENTITY_REF_RE = __import__("re").compile(r"(?:catalog:)?(?:([A-Za-z]+):)?(?:([a-z0-9._-]+)/)?([A-Za-z0-9._-]{1,100})")
KEEP_ANNOTATIONS = ("github.com/project-slug", "backstage.io/source-location", "backstage.io/techdocs-ref",
                    "backstage.io/techdocs-entity", "change-intel/module", "change-intel/role")


def parse_entity_ref(ref: str) -> tuple[str, str, str] | None:
    """'component:default/x', 'catalog:component:default/x', 'api:x' or 'x' (a component) -> (kind, namespace, name)."""
    m = ENTITY_REF_RE.fullmatch(ref.strip())
    if not m:
        return None
    return (m.group(1) or "component").lower(), m.group(2) or "default", m.group(3)


def entity_summary(e: dict) -> dict:
    """What the assistant needs from an entity: no managed-by noise, only the annotations that say where things are."""
    kind, ns, name = entity_ref(e)
    m = e.get("metadata", {})
    ann = {k: v for k, v in (m.get("annotations") or {}).items() if k in KEEP_ANNOTATIONS}
    return {"ref": f"catalog:{kind}:{ns}/{name}", "url": f"/catalog/{ns}/{kind}/{name}", "kind": kind, "name": name,
            "title": m.get("title"), "description": m.get("description"), "tags": m.get("tags") or [],
            "links": [{"title": l.get("title"), "url": l.get("url")} for l in m.get("links") or []],
            "annotations": ann, "spec": e.get("spec") or {},
            "relations": [{"type": r.get("type"), "target": r.get("targetRef")} for r in e.get("relations") or []][:60]}


def entity_ref(e: dict) -> tuple[str, str, str]:
    m = e.get("metadata", {})
    return e.get("kind", "").lower(), m.get("namespace") or "default", m.get("name", "")


def catalog_docs(entities: Iterable[dict]) -> list[Doc]:
    out = []
    for e in entities:
        kind, ns, name = entity_ref(e)
        m, spec = e.get("metadata", {}), e.get("spec", {}) or {}
        parts = [f"Backstage {kind} {m.get('title') or name}", m.get("description") or ""]
        for k in ("type", "lifecycle", "owner", "system", "domain"):
            if spec.get(k):
                parts.append(f"{k}: {spec[k]}")
        if m.get("tags"):
            parts.append("tags: " + ", ".join(m["tags"]))
        rel = [f"{r['type']} {r.get('targetRef')}" for r in e.get("relations", []) if r.get("targetRef")][:25]
        if rel:
            parts.append("relations: " + "; ".join(rel))
        if m.get("links"):
            parts.append("links: " + ", ".join(l.get("title") or l.get("url", "") for l in m["links"]))
        out.append(Doc(ref=f"catalog:{kind}:{ns}/{name}", source="catalog", kind=kind, title=m.get("title") or name,
                       text=_clip(". ".join(p for p in parts if p)), url=f"/catalog/{ns}/{kind}/{name}",
                       meta={"type": spec.get("type"), "owner": spec.get("owner")}))
    return out


def techdocs_docs(bs: Backstage, entities: Iterable[dict]) -> list[Doc]:
    """Each section of each entity's TechDocs (from the search index TechDocs builds with the site)."""
    out = []
    for e in entities:
        if "backstage.io/techdocs-ref" not in (e.get("metadata", {}).get("annotations") or {}):
            continue
        kind, ns, name = entity_ref(e)
        for d in bs.techdocs_index(ns, kind, name):
            text = _clip(f"{d.get('title', '')}. {d.get('text', '')}")
            if len(text) < 40:
                continue
            loc = d.get("location", "")
            out.append(Doc(ref=f"doc:{ns}/{kind}/{name}/{loc}", source="doc", kind="section",
                           title=f"{d.get('title') or name} ({name} docs)", text=text,
                           url=f"/docs/{ns}/{kind}/{name}/{loc}", meta={"entity": f"{kind}:{ns}/{name}"}))
    return out


# ── the index ─────────────────────────────────────────────────────────
class SemanticIndex:
    """Docs and their vectors in memory; vectors cached on disk by text, so unchanged docs are never re-embedded."""

    def __init__(self, data_dir: Path, embedder: Embedder):
        self.data_dir, self.embedder = data_dir, embedder
        self.cache_path = data_dir / "semantic_cache.npz"
        self.docs: list[Doc] = []
        self.by_ref: dict[str, Doc] = {}
        self.vectors = np.zeros((0, 0), dtype=np.float32)
        self.built_at: float | None = None
        self.counts: dict[str, int] = {}
        self.skipped: dict[str, str] = {}
        self._lock = threading.Lock()

    def _load_cache(self) -> dict[str, np.ndarray]:
        try:
            z = np.load(self.cache_path, allow_pickle=False)
            return dict(zip(z["keys"].tolist(), z["vectors"]))
        except (OSError, KeyError, ValueError):
            return {}

    def _save_cache(self, cache: dict[str, np.ndarray]) -> None:
        if not cache:
            return
        keys = list(cache)
        tmp = self.cache_path.with_name("semantic_cache.tmp.npz")
        np.savez(tmp, keys=np.array(keys), vectors=np.stack([cache[k] for k in keys]))
        os.replace(tmp, self.cache_path)

    def build(self, docs: list[Doc], skipped: dict[str, str] | None = None) -> dict:
        """Replace the index with these docs. Returns how many were embedded and how many came from the cache."""
        start = time.time()
        cache = self._load_cache()
        keys = [d.key() for d in docs]
        missing = [i for i, k in enumerate(keys) if k not in cache]
        if missing:
            fresh = self.embedder.embed([docs[i].text for i in missing])
            for i, v in zip(missing, fresh):
                cache[keys[i]] = v
        live = set(keys)
        self._save_cache({k: v for k, v in cache.items() if k in live})
        vectors = np.stack([cache[k] for k in keys]) if docs else np.zeros((0, 0), dtype=np.float32)
        counts: dict[str, int] = {}
        for d in docs:
            counts[d.source] = counts.get(d.source, 0) + 1
        with self._lock:
            self.docs, self.vectors = docs, vectors
            self.by_ref = {d.ref: d for d in docs}
            self.built_at, self.counts, self.skipped = time.time(), counts, dict(skipped or {})
        return {"docs": len(docs), "embedded": len(missing), "cached": len(docs) - len(missing),
                "seconds": round(time.time() - start, 1)}

    def search(self, query: str, k: int = 8, sources: Iterable[str] | None = None, kinds: Iterable[str] | None = None,
               min_score: float = 0.0) -> list[dict]:
        with self._lock:
            docs, vectors = self.docs, self.vectors
        if not docs or not query.strip():
            return []
        q = self.embedder.embed_query(query)
        scores = vectors @ q
        want_s, want_k = set(sources or []), set(kinds or [])
        order = np.argsort(-scores)
        out, tickets = [], set()
        for i in order:
            d = docs[int(i)]
            if (want_s and d.source not in want_s) or (want_k and d.kind not in want_k):
                continue
            if d.source == "run":                     # one hit per ticket: its runs read almost the same
                if d.meta.get("ticket") in tickets:
                    continue
                tickets.add(d.meta.get("ticket"))
            s = float(scores[int(i)])
            if s < min_score:
                break
            out.append({"ref": d.ref, "source": d.source, "kind": d.kind, "title": d.title, "url": d.url,
                        "score": round(s, 3), "snippet": d.text[:300], **{k2: v for k2, v in d.meta.items() if v}})
            if len(out) >= k:
                break
        return out

    def get(self, ref: str) -> Doc | None:
        return self.by_ref.get(ref)

    def status(self) -> dict:
        return {"model": MODEL, "docs": len(self.docs), "by_source": self.counts, "built_at": self.built_at,
                "skipped": self.skipped}


class SemanticService:
    """Keeps the index fresh: built at start-up, after re-indexing the code, and every few minutes (catalog and docs
    change on their own). One build at a time."""

    def __init__(self, ctx, embedder: Embedder | None = None, backstage: Backstage | None = None):
        self.ctx = ctx
        self.index = SemanticIndex(ctx.s.data, embedder or FastEmbedder(ctx.s.data / "models"))
        self.backstage = backstage or Backstage()
        self._build_lock = threading.Lock()
        self.last: dict = {}
        self.error: str | None = None

    def collect(self) -> tuple[list[Doc], dict[str, str]]:
        docs, skipped = [], {}
        g = self.ctx.store.load_graph()
        docs += code_docs(g, self.ctx.blob, self.ctx.repo.url, self.ctx.repo.branch)
        docs += run_docs(self.ctx.store)
        if not self.backstage.enabled:
            skipped["catalog"] = skipped["doc"] = "no Backstage token (CI_BACKSTAGE_TOKEN)"
        else:
            try:
                ents = self.backstage.entities()
                docs += catalog_docs(ents)
                docs += techdocs_docs(self.backstage, ents)
            except httpx.HTTPError as e:
                skipped["catalog"] = skipped["doc"] = f"Backstage not reachable: {e}"
        return docs, skipped

    def refresh(self) -> dict:
        with self._build_lock:
            try:
                docs, skipped = self.collect()
                self.last = self.index.build(docs, skipped)
                self.error = None
                log.info("semantic index: %s", self.last)
            except Exception as e:                    # never takes the engine down
                self.error = f"{type(e).__name__}: {e}"
                log.warning("semantic index build failed: %s", self.error)
            return self.status()

    def status(self) -> dict:
        return {**self.index.status(), "last_build": self.last, "error": self.error}

    def start(self, every_s: float = 900) -> None:
        def loop():
            time.sleep(3)
            while True:
                self.refresh()
                time.sleep(every_s)
        threading.Thread(target=loop, name="semantic-index", daemon=True).start()
