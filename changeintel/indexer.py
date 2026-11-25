"""Repository indexer: full first build, incremental afterwards.

Incremental strategy:
  1. File identity = git blob hash (or content sha1 for an uncommitted worktree).
  2. Facts are cached per (path, hash); only new/changed files are parsed.
  3. Linking runs over all cached facts in memory (cheap; cross-file edges must be re-resolved
     when any file they point at changes).
  4. The stored graph is updated with the node/edge *delta* only, and the delta is recorded
     per snapshot so the UI can show what each commit changed in the graph.
"""
from __future__ import annotations

import hashlib
import subprocess
import re
import time
from collections import Counter
from pathlib import Path

from .github import GitHubRepo, git
from .graph_builder import build_graph
from .java_extract import FACTS_VERSION, extract_java
from .project_extract import extract_config, extract_pom, extract_readme, extract_sql, extract_workflow
from .store import Edge, Graph, Node, Store

CONFIG_RE = re.compile(r"(^|/)(application|bootstrap)(-[\w-]+)?\.(ya?ml|properties)$")
FIX_RE = re.compile(r"^(fix|hotfix|bug)|\bfix(es|ed)?\b|\brevert\b", re.I)


def relevant(path: str) -> bool:
    return (path.endswith(".java") or path.endswith("pom.xml") or bool(CONFIG_RE.search(path))
            or (path.endswith(".sql") and "/db/" in path) or path.startswith(".github/workflows/")
            or path == "README.md" or path.endswith(("Dockerfile", "docker-compose.yml")))


def extract(path: str, data: bytes) -> dict:
    if path.endswith(".java"):
        return extract_java(data)
    if path.endswith("pom.xml"):
        return extract_pom(data)
    if CONFIG_RE.search(path):
        return extract_config(data, Path(path).name)
    if path.endswith(".sql"):
        return extract_sql(data)
    if path.startswith(".github/workflows/"):
        return extract_workflow(data)
    if path.endswith(".md"):
        return extract_readme(data)
    return {"lang": "other", "loc": data.count(b"\n") + 1}


class Indexer:
    def __init__(self, store: Store, repo: GitHubRepo):
        self.store, self.repo = store, repo

    # ── facts ──────────────────────────────────────────────────
    def _blob_hashes(self, ref: str) -> dict[str, str]:
        out = {}
        for line in git(self.repo.path, "ls-tree", "-r", ref).splitlines():
            meta, path = line.split("\t", 1)
            _, typ, sha = meta.split()
            if typ == "blob" and relevant(path):
                out[path] = sha
        return out

    def _worktree_hashes(self, root: Path) -> dict[str, str]:
        files = git(root, "ls-files", "--cached", "--others", "--exclude-standard").splitlines()
        out = {}
        for p in files:
            fp = root / p
            if relevant(p) and fp.is_file():
                out[p] = "wt-" + hashlib.sha1(fp.read_bytes()).hexdigest()
        return out

    def collect(self, root: Path, hashes: dict[str, str], ref: str | None = None) -> tuple[dict[str, dict], dict]:
        facts, parsed, cached = {}, 0, 0
        for path, h in hashes.items():
            f = self.store.get_facts(path, h, FACTS_VERSION)
            if f is None:
                if ref:  # read the exact blob bytes for this commit
                    data = subprocess.run(["git", "-C", str(root), "cat-file", "blob", h],
                                          capture_output=True, check=True).stdout
                else:
                    data = (root / path).read_bytes()
                f = extract(path, data)
                self.store.put_facts(path, h, FACTS_VERSION, f)
                parsed += 1
            else:
                cached += 1
            facts[path] = f
        return facts, {"parsed": parsed, "cached": cached}

    # ── history overlay ────────────────────────────────────────
    def _history(self, g: Graph, limit: int = 100) -> None:
        churn, fixes = Counter(), Counter()
        for c in self.repo.log(limit):
            cid = f"commit:{c['sha'][:12]}"
            g.add_node(Node(id=cid, kind="commit", name=c["subject"][:120],
                            attrs={"sha": c["sha"], "author": c["author"], "date": c["date"],
                                   "url": self.repo.commit_url(c["sha"]), "fix": bool(FIX_RE.search(c["subject"]))}))
            for f in c["files"]:
                churn[f] += 1
                if FIX_RE.search(c["subject"]):
                    fixes[f] += 1
                g.add_edge(Edge(cid, f"file:{f}", "MODIFIES", "git", 1.0, {}))
        for nid, n in g.nodes.items():
            if n.kind == "file":
                n.attrs["churn"] = churn.get(n.file, 0)
                n.attrs["fix_commits"] = fixes.get(n.file, 0)
                n.attrs["url"] = self.repo.blob_url(n.file)

    # ── entry points ───────────────────────────────────────────
    def index(self, force_full: bool = False) -> dict:
        t0 = time.time()
        sha = self.repo.head()
        prev = self.store.latest_snapshot(self.repo.slug)
        if prev and prev["commit_sha"] == sha and not force_full:
            return {**prev, "noop": True}
        hashes = self._blob_hashes(sha)
        changed = []
        if prev and prev.get("commit_sha"):
            try:
                changed = self.repo.changed_files(prev["commit_sha"], sha)
            except Exception:
                changed = []
        facts, fstats = self.collect(self.repo.path, hashes, ref=sha)
        g = build_graph(self.repo.name, self.repo.url, sha, facts)
        self._history(g)
        kind = "full" if (prev is None or force_full) else "incremental"
        sid = self.store.create_snapshot(self.repo.slug, sha, self.repo.branch, kind, prev["id"] if prev else None, hashes)
        delta = self.store.apply_graph(g, sid)
        stats = {**g.stats(), **fstats, "delta": delta, "changed_files": [p for _, p in changed][:200],
                 "duration_s": round(time.time() - t0, 2), "files": len(hashes)}
        self.store.finish_snapshot(sid, stats)
        return {"id": sid, "commit_sha": sha, "kind": kind, "stats": stats}

    def graph_for_worktree(self, root: Path) -> Graph:
        """Build (but do not persist) the graph for a working tree, e.g. a change branch."""
        hashes = self._worktree_hashes(root)
        facts, _ = self.collect(root, hashes)
        g = build_graph(self.repo.name, self.repo.url, "worktree", facts)
        return g
