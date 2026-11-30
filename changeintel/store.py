"""SQLite persistence: current graph, per-file fact cache, snapshot change log, runs and events.

Why SQLite: the whole subscription-engine graph is a few thousand nodes. Traversal runs on an
in-memory adjacency index loaded from these tables (milliseconds), so a graph database server
would add operational cost without adding capability. The schema is plain enough to move to
Postgres unchanged if multi-repo scale ever needs it.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS file_facts (
  path TEXT NOT NULL, hash TEXT NOT NULL, version INTEGER NOT NULL, facts TEXT NOT NULL,
  PRIMARY KEY (path, hash, version));
CREATE TABLE IF NOT EXISTS snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT NOT NULL, commit_sha TEXT, branch TEXT,
  kind TEXT NOT NULL, created_at REAL NOT NULL, parent_id INTEGER, stats TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS snapshot_files (
  snapshot_id INTEGER NOT NULL, path TEXT NOT NULL, hash TEXT NOT NULL,
  PRIMARY KEY (snapshot_id, path));
CREATE TABLE IF NOT EXISTS nodes (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, module TEXT, file TEXT,
  line_start INTEGER, line_end INTEGER, attrs TEXT NOT NULL, fingerprint TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS nodes_kind ON nodes(kind);
CREATE INDEX IF NOT EXISTS nodes_file ON nodes(file);
CREATE TABLE IF NOT EXISTS edges (
  src TEXT NOT NULL, dst TEXT NOT NULL, kind TEXT NOT NULL, derivation TEXT NOT NULL,
  confidence REAL NOT NULL, attrs TEXT NOT NULL, PRIMARY KEY (src, dst, kind));
CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst);
CREATE TABLE IF NOT EXISTS graph_changes (
  snapshot_id INTEGER NOT NULL, entity TEXT NOT NULL, key TEXT NOT NULL, op TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS graph_changes_snap ON graph_changes(snapshot_id);
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL, title TEXT, state TEXT NOT NULL, stage TEXT,
  created_at REAL NOT NULL, updated_at REAL NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, ts REAL NOT NULL, stage TEXT,
  type TEXT NOT NULL, message TEXT NOT NULL, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS events_run ON events(run_id, id);
CREATE TABLE IF NOT EXISTS approvals (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, gate TEXT NOT NULL,
  decision TEXT NOT NULL, actor TEXT, comment TEXT, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS llm_cache (
  key TEXT PRIMARY KEY, stage TEXT NOT NULL, run_id TEXT, created_at REAL NOT NULL, output TEXT NOT NULL, meta TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS test_baselines (
  id INTEGER PRIMARY KEY AUTOINCREMENT, commit_sha TEXT NOT NULL, module TEXT NOT NULL,
  ts REAL NOT NULL, summary TEXT NOT NULL, results TEXT NOT NULL);
"""


@dataclass
class Node:
    id: str
    kind: str
    name: str
    module: str | None = None
    file: str | None = None
    line_start: int | None = None
    line_end: int | None = None
    attrs: dict = field(default_factory=dict)

    def fingerprint(self) -> str:
        return json.dumps([self.kind, self.name, self.module, self.file, self.line_start, self.line_end,
                           self.attrs], sort_keys=True, default=str)

    def to_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "name": self.name, "module": self.module, "file": self.file,
                "line_start": self.line_start, "line_end": self.line_end, "attrs": self.attrs}


@dataclass
class Edge:
    src: str
    dst: str
    kind: str
    derivation: str
    confidence: float
    attrs: dict = field(default_factory=dict)

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.src, self.dst, self.kind)

    def to_dict(self) -> dict:
        return {"src": self.src, "dst": self.dst, "kind": self.kind, "derivation": self.derivation,
                "confidence": self.confidence, "attrs": self.attrs}


class Graph:
    """In-memory graph with forward/backward adjacency."""

    def __init__(self, nodes: dict[str, Node] | None = None, edges: list[Edge] | None = None):
        self.nodes: dict[str, Node] = nodes or {}
        self.edges: dict[tuple, Edge] = {}
        self.out: dict[str, list[Edge]] = defaultdict(list)
        self.inc: dict[str, list[Edge]] = defaultdict(list)
        for e in edges or []:
            self.add_edge(e)

    def add_node(self, n: Node) -> Node:
        existing = self.nodes.get(n.id)
        if existing is not None:
            existing.attrs.update({k: v for k, v in n.attrs.items() if k not in existing.attrs})
            return existing
        self.nodes[n.id] = n
        return n

    def add_edge(self, e: Edge) -> None:
        if e.src == e.dst or e.src not in self.nodes or e.dst not in self.nodes:
            return
        prev = self.edges.get(e.key)
        if prev is not None:
            if e.confidence > prev.confidence:
                prev.confidence, prev.derivation = e.confidence, e.derivation
            for k, v in e.attrs.items():
                if isinstance(v, list) and isinstance(prev.attrs.get(k), list):
                    prev.attrs[k] = sorted(set(prev.attrs[k]) | set(v), key=str)[:20]
            return
        self.edges[e.key] = e
        self.out[e.src].append(e)
        self.inc[e.dst].append(e)

    def children(self, node_id: str, kind: str = "CONTAINS") -> list[str]:
        return [e.dst for e in self.out.get(node_id, []) if e.kind == kind]

    def parent(self, node_id: str) -> str | None:
        return next((e.src for e in self.inc.get(node_id, []) if e.kind == "CONTAINS"), None)

    def ancestors(self, node_id: str) -> list[str]:
        out, cur = [], self.parent(node_id)
        while cur and cur not in out:
            out.append(cur)
            cur = self.parent(cur)
        return out

    def stats(self) -> dict:
        by_kind: dict[str, int] = defaultdict(int)
        for n in self.nodes.values():
            by_kind[n.kind] += 1
        by_edge: dict[str, int] = defaultdict(int)
        for e in self.edges.values():
            by_edge[e.kind] += 1
        return {"nodes": len(self.nodes), "edges": len(self.edges),
                "node_kinds": dict(sorted(by_kind.items())), "edge_kinds": dict(sorted(by_edge.items()))}


VOLATILE_ATTRS = {"churn", "fix_commits", "url", "commit", "loc"}


def structural_fingerprint(n: "Node") -> str:
    """Identity of a node's code structure: ignores line positions and git-history attributes."""
    attrs = {k: v for k, v in n.attrs.items() if k not in VOLATILE_ATTRS}
    return json.dumps([n.kind, n.name, n.module, n.file, attrs], sort_keys=True, default=str)


def structural_diff(old: Graph, new: Graph) -> dict:
    """Diff of code structure only (used for planned-vs-actual): commit nodes and history are ignored."""
    keep = lambda g: {k: n for k, n in g.nodes.items() if n.kind not in ("commit", "repository")}
    o, n = keep(old), keep(new)
    added = [k for k in n if k not in o]
    removed = [k for k in o if k not in n]
    modified = [k for k in n if k in o and structural_fingerprint(o[k]) != structural_fingerprint(n[k])]
    ek = lambda g, ids: {k for k in g.edges if k[0] in ids and k[1] in ids and k[2] != "MODIFIES"}
    oe, ne = ek(old, o), ek(new, n)
    return {"nodes_added": added, "nodes_removed": removed, "nodes_modified": modified,
            "edges_added": sorted(ne - oe), "edges_removed": sorted(oe - ne)}


def diff_graphs(old: Graph, new: Graph) -> dict:
    """Structural diff used for incremental updates and the before/after view."""
    added = [k for k in new.nodes if k not in old.nodes]
    removed = [k for k in old.nodes if k not in new.nodes]
    modified = [k for k, n in new.nodes.items() if k in old.nodes and old.nodes[k].fingerprint() != n.fingerprint()]
    e_added = [k for k in new.edges if k not in old.edges]
    e_removed = [k for k in old.edges if k not in new.edges]
    return {"nodes_added": added, "nodes_removed": removed, "nodes_modified": modified,
            "edges_added": e_added, "edges_removed": e_removed}


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._lock = threading.RLock()
        with self.conn() as c:
            c.executescript(SCHEMA)
        self._graph_cache: Graph | None = None
        self.listeners: list = []          # called with run_id after every timeline event (e.g. the Langfuse exporter)

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            self._local.conn = c
        return c

    # ── fact cache ──────────────────────────────────────────────
    def get_facts(self, path: str, h: str, version: int) -> dict | None:
        r = self.conn().execute("SELECT facts FROM file_facts WHERE path=? AND hash=? AND version=?",
                                (path, h, version)).fetchone()
        return json.loads(r["facts"]) if r else None

    def put_facts(self, path: str, h: str, version: int, facts: dict) -> None:
        with self.conn() as c:
            c.execute("INSERT OR REPLACE INTO file_facts VALUES (?,?,?,?)", (path, h, version, json.dumps(facts)))

    # ── graph ───────────────────────────────────────────────────
    def load_graph(self) -> Graph:
        with self._lock:
            if self._graph_cache is not None:
                return self._graph_cache
            c = self.conn()
            nodes = {r["id"]: Node(r["id"], r["kind"], r["name"], r["module"], r["file"], r["line_start"],
                                   r["line_end"], json.loads(r["attrs"])) for r in c.execute("SELECT * FROM nodes")}
            g = Graph(nodes)
            for r in c.execute("SELECT * FROM edges"):
                g.add_edge(Edge(r["src"], r["dst"], r["kind"], r["derivation"], r["confidence"], json.loads(r["attrs"])))
            self._graph_cache = g
            return g

    def apply_graph(self, new: Graph, snapshot_id: int) -> dict:
        """Write only the delta between the stored graph and `new`."""
        with self._lock:
            old = self.load_graph()
            d = diff_graphs(old, new)
            c = self.conn()
            with c:
                for nid in d["nodes_removed"]:
                    c.execute("DELETE FROM nodes WHERE id=?", (nid,))
                for nid in d["nodes_added"] + d["nodes_modified"]:
                    n = new.nodes[nid]
                    c.execute("INSERT OR REPLACE INTO nodes VALUES (?,?,?,?,?,?,?,?,?)",
                              (n.id, n.kind, n.name, n.module, n.file, n.line_start, n.line_end,
                               json.dumps(n.attrs, default=str), n.fingerprint()))
                for k in d["edges_removed"]:
                    c.execute("DELETE FROM edges WHERE src=? AND dst=? AND kind=?", k)
                for k in d["edges_added"]:
                    e = new.edges[k]
                    c.execute("INSERT OR REPLACE INTO edges VALUES (?,?,?,?,?,?)",
                              (e.src, e.dst, e.kind, e.derivation, e.confidence, json.dumps(e.attrs, default=str)))
                # edge attribute/confidence updates on surviving edges
                for k, e in new.edges.items():
                    o = old.edges.get(k)
                    if o is not None and (o.confidence != e.confidence or o.attrs != e.attrs or o.derivation != e.derivation):
                        c.execute("UPDATE edges SET derivation=?, confidence=?, attrs=? WHERE src=? AND dst=? AND kind=?",
                                  (e.derivation, e.confidence, json.dumps(e.attrs, default=str), *k))
                rows = ([("node", k, "add") for k in d["nodes_added"]] + [("node", k, "remove") for k in d["nodes_removed"]]
                        + [("node", k, "modify") for k in d["nodes_modified"]]
                        + [("edge", "|".join(k), "add") for k in d["edges_added"]]
                        + [("edge", "|".join(k), "remove") for k in d["edges_removed"]])
                c.executemany("INSERT INTO graph_changes VALUES (?,?,?,?)", [(snapshot_id, *r) for r in rows])
            self._graph_cache = new
            return {k: len(v) for k, v in d.items()}

    # ── snapshots ───────────────────────────────────────────────
    def latest_snapshot(self, repo: str) -> dict | None:
        r = self.conn().execute("SELECT * FROM snapshots WHERE repo=? ORDER BY id DESC LIMIT 1", (repo,)).fetchone()
        return self._snap(r) if r else None

    def snapshots(self, repo: str, limit: int = 50) -> list[dict]:
        return [self._snap(r) for r in self.conn().execute(
            "SELECT * FROM snapshots WHERE repo=? ORDER BY id DESC LIMIT ?", (repo, limit))]

    @staticmethod
    def _snap(r) -> dict:
        d = dict(r)
        d["stats"] = json.loads(d["stats"])
        return d

    def create_snapshot(self, repo: str, sha: str | None, branch: str | None, kind: str,
                        parent_id: int | None, files: dict[str, str]) -> int:
        with self.conn() as c:
            cur = c.execute("INSERT INTO snapshots (repo, commit_sha, branch, kind, created_at, parent_id, stats) "
                            "VALUES (?,?,?,?,?,?,?)", (repo, sha, branch, kind, time.time(), parent_id, "{}"))
            sid = cur.lastrowid
            c.executemany("INSERT INTO snapshot_files VALUES (?,?,?)", [(sid, p, h) for p, h in files.items()])
            return sid

    def finish_snapshot(self, sid: int, stats: dict) -> None:
        with self.conn() as c:
            c.execute("UPDATE snapshots SET stats=? WHERE id=?", (json.dumps(stats), sid))

    def snapshot_files(self, sid: int) -> dict[str, str]:
        return {r["path"]: r["hash"] for r in self.conn().execute(
            "SELECT path, hash FROM snapshot_files WHERE snapshot_id=?", (sid,))}

    def snapshot_changes(self, sid: int) -> list[dict]:
        return [dict(r) for r in self.conn().execute("SELECT entity, key, op FROM graph_changes WHERE snapshot_id=?", (sid,))]

    # ── runs / events / approvals ───────────────────────────────
    def save_run(self, run: dict) -> None:
        now = time.time()
        with self.conn() as c:
            c.execute("INSERT INTO runs (id, ticket_id, title, state, stage, created_at, updated_at, data) VALUES (?,?,?,?,?,?,?,?) "
                      "ON CONFLICT(id) DO UPDATE SET title=excluded.title, state=excluded.state, stage=excluded.stage, "
                      "updated_at=excluded.updated_at, data=excluded.data",
                      (run["id"], run["ticket_id"], run.get("title"), run["state"], run.get("stage"),
                       run.get("created_at", now), now, json.dumps(run, default=str)))

    def get_run(self, run_id: str) -> dict | None:
        r = self.conn().execute("SELECT data FROM runs WHERE id=?", (run_id,)).fetchone()
        return json.loads(r["data"]) if r else None

    def run_number(self, run_id: str) -> int | None:
        """1 for a ticket's first run, 2 for its second, ... (runs are never deleted, so the number is stable)."""
        r = self.conn().execute("SELECT ticket_id, created_at FROM runs WHERE id=?", (run_id,)).fetchone()
        if not r:
            return None
        return self.conn().execute("SELECT COUNT(*) FROM runs WHERE ticket_id=? AND created_at<=?",
                                   (r["ticket_id"], r["created_at"])).fetchone()[0]

    def list_runs(self, limit: int = 50) -> list[dict]:
        return [dict(r) for r in self.conn().execute(
            "SELECT id, ticket_id, title, state, stage, created_at, updated_at FROM runs ORDER BY created_at DESC LIMIT ?", (limit,))]

    def add_event(self, run_id: str, stage: str | None, type_: str, message: str, data: dict | None = None) -> dict:
        ts = time.time()
        with self.conn() as c:
            cur = c.execute("INSERT INTO events (run_id, ts, stage, type, message, data) VALUES (?,?,?,?,?,?)",
                            (run_id, ts, stage, type_, message, json.dumps(data or {}, default=str)))
        for listener in self.listeners:
            try:
                listener(run_id)
            except Exception:
                pass
        return {"id": cur.lastrowid, "run_id": run_id, "ts": ts, "stage": stage, "type": type_, "message": message, "data": data or {}}

    def events(self, run_id: str, after: int = 0) -> list[dict]:
        out = []
        for r in self.conn().execute("SELECT * FROM events WHERE run_id=? AND id>? ORDER BY id", (run_id, after)):
            d = dict(r)
            d["data"] = json.loads(d["data"])
            out.append(d)
        return out

    def add_approval(self, run_id: str, gate: str, decision: str, actor: str | None, comment: str | None) -> None:
        with self.conn() as c:
            c.execute("INSERT INTO approvals (run_id, gate, decision, actor, comment, ts) VALUES (?,?,?,?,?,?)",
                      (run_id, gate, decision, actor, comment, time.time()))

    def approvals(self, run_id: str) -> list[dict]:
        return [dict(r) for r in self.conn().execute("SELECT * FROM approvals WHERE run_id=? ORDER BY id", (run_id,))]

    # ── LLM result cache ───────────────────────────────────────
    def cache_get(self, key: str) -> dict | None:
        r = self.conn().execute("SELECT * FROM llm_cache WHERE key=?", (key,)).fetchone()
        return {"output": json.loads(r["output"]), "meta": json.loads(r["meta"]), "run_id": r["run_id"],
                "created_at": r["created_at"]} if r else None

    def cache_put(self, key: str, stage: str, run_id: str, output: dict, meta: dict) -> None:
        with self.conn() as c:
            c.execute("INSERT OR REPLACE INTO llm_cache VALUES (?,?,?,?,?,?)",
                      (key, stage, run_id, time.time(), json.dumps(output), json.dumps(meta)))

    # ── test baselines ─────────────────────────────────────────
    def save_baseline(self, sha: str, module: str, summary: dict, results: list[dict]) -> None:
        with self.conn() as c:
            c.execute("INSERT INTO test_baselines (commit_sha, module, ts, summary, results) VALUES (?,?,?,?,?)",
                      (sha, module, time.time(), json.dumps(summary), json.dumps(results)))

    def baselines(self, sha: str | None = None) -> list[dict]:
        q = "SELECT * FROM test_baselines" + (" WHERE commit_sha=?" if sha else "") + " ORDER BY id"
        out = {}
        for r in self.conn().execute(q, (sha,) if sha else ()):
            d = dict(r)
            d["summary"], d["results"] = json.loads(d["summary"]), json.loads(d["results"])
            out[d["module"]] = d  # latest per module wins
        return list(out.values())
