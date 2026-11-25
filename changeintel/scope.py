"""Scope guard: every file change the implementation agent attempts is checked against the approved plan.

Decisions:
  allow  planned file, or a test in the module being changed
  flag   allowed, but listed for human review (unplanned file in the module, database migration,
         configuration, security-related code, build file, new outbound HTTP target)
  block  refused: outside the worktree, another service, CI, generated code, secrets, build-rewritten files,
         importing another service's internal classes (service-boundary violation)
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

from .store import Graph

SECRET = re.compile(r"(^|/)(\.env|.*secret.*|.*credential.*|.*\.pem|.*\.key|.*\.p12|.*\.jks)$", re.I)
SECURITY = re.compile(r"/(security|auth|filter)/|Security|Auth(entication|orization)?\w*\.java$|JwtFilter")
CONFIG = re.compile(r"(^|/)(application|bootstrap)(-[\w-]+)?\.(ya?ml|properties)$")
IMPORT = re.compile(r"^\s*import\s+(?:static\s+)?([\w.]+)\s*;", re.M)
HTTP_LITERAL = re.compile(r"https?://[\w.-]+(?::\d+)?|\$\{[\w.-]*url[\w.-]*\}", re.I)


def choose_slice(run: dict) -> dict:
    """Reduced scope: implement only the plan steps that live entirely in the plan's main service.
    Everything else is deferred and reported as a follow-up."""
    steps = (run.get("plan") or {}).get("steps", [])
    mod_of = lambda f: f.split("/", 1)[0] if "/" in f else None   # root files (README, pom) belong to no service
    counts: dict[str, int] = {}
    for st in steps:
        for f in st["files"] + st["new_files"]:
            m = mod_of(f)
            if m:
                counts[m] = counts.get(m, 0) + 1
    if not counts:
        raise ValueError("the approved plan lists no files")
    module = max(counts, key=lambda m: (counts[m], m))
    inc, deferred = [], []
    for st in steps:
        mods = {mod_of(f) for f in st["files"] + st["new_files"]} - {None}
        (inc if mods and mods <= {module} else deferred).append(st)
    planned = sorted({f for st in inc for f in st["files"] + st["new_files"] if mod_of(f) == module})
    return {"module": module, "steps": [st["n"] for st in inc], "deferred_steps": [st["n"] for st in deferred],
            "deferred": [{"n": st["n"], "title": st["title"],
                          "modules": sorted({mod_of(f) or "(repository root)" for f in st["files"] + st["new_files"]})}
                         for st in deferred],
            "planned_files": planned}


class ScopeGuard:
    def __init__(self, g: Graph, run: dict):
        im = run["implementation"]
        self.g = g
        self.slice = im["slice"]
        self.module = self.slice["module"]
        self.planned = set(self.slice["planned_files"])
        self.drift = set(im.get("baseline", {}).get("build_drift", []))
        self.allowed_targets = {d["to_module"] for d in (run.get("impact") or {}).get("new_dependencies", [])
                                if d.get("from_module") in (None, self.module)}
        # package prefix -> module, to recognise imports of another service's internals
        self.pkg_module: dict[str, str] = {}
        for n in g.nodes.values():
            if n.kind == "package" and n.module:
                self.pkg_module[n.name] = n.module
        self.port_module: dict[int, list[tuple[str, str]]] = {}
        for n in g.nodes.values():
            if n.kind == "module" and n.attrs.get("port"):
                self.port_module.setdefault(n.attrs["port"], []).append((n.name, n.attrs.get("status") or "?"))
        self.maven_deps = {e.dst.removeprefix("module:") for e in g.out.get(f"module:{self.module}", [])
                           if e.kind == "DEPENDS_ON" and e.dst.startswith("module:")}
        self.decisions: list[dict] = []

    # ── paths ──────────────────────────────────────────────────
    def check_path(self, path: str) -> dict:
        p = str(PurePosixPath(path))
        reasons_block, reasons_flag = [], []
        if path.startswith("/") or ".." in PurePosixPath(path).parts:
            reasons_block.append("path outside the worktree")
        elif p.startswith(".git/") or p == ".git":
            reasons_block.append("git internals")
        elif p.startswith(".github/") or p.endswith((".gitlab-ci.yml", "Jenkinsfile")):
            reasons_block.append("CI configuration")
        elif not p.startswith(self.module + "/"):
            reasons_block.append(f"outside the service being changed ({self.module}); deferred to a follow-up")
        elif "/src/generated/" in p or p in self.drift:
            reasons_block.append("generated code")
        elif SECRET.search(p):
            reasons_block.append("secrets/credentials file")
        if not reasons_block:
            is_test = "/src/test/" in p
            if p not in self.planned and not is_test:
                reasons_flag.append("not in the approved plan")
            if "/db/migration/" in p or p.endswith(".sql"):
                reasons_flag.append("database change")
            if CONFIG.search(p):
                reasons_flag.append("configuration change")
            if SECURITY.search(p):
                reasons_flag.append("security-related code")
            if p.endswith("pom.xml"):
                reasons_flag.append("build/dependency change")
        decision = "block" if reasons_block else "flag" if reasons_flag else "allow"
        return {"path": p, "decision": decision, "reasons": reasons_block or reasons_flag}

    # ── content ────────────────────────────────────────────────
    def check_content(self, path: str, old: str, new: str) -> dict:
        """Look at what the change adds: imports of other services' internals, new outbound HTTP targets."""
        added_imports = set(IMPORT.findall(new)) - set(IMPORT.findall(old))
        block, flag = [], []
        for imp in sorted(added_imports):
            mod = self._module_of_import(imp)
            if mod and mod != self.module and mod not in self.maven_deps:
                block.append(f"imports {imp}, internal to {mod} (service-boundary violation)")
        added_http = set(HTTP_LITERAL.findall(new)) - set(HTTP_LITERAL.findall(old))
        if added_http and not path.endswith(("Test.java", "IT.java")):
            flag.append("new outbound service dependency: " + ", ".join(sorted(added_http))
                        + ("" if self.allowed_targets else " (none planned)"))
            for url in sorted(added_http):
                m = re.search(r":(\d+)\b", url)
                if not m:
                    continue
                port = int(m.group(1))
                owners = self.port_module.get(port, [])
                names = [n for n, _ in owners]
                planned = sorted(self.allowed_targets)
                if not owners:
                    flag.append(f"{url}: no service in this repository listens on port {port}"
                                + (f" (planned target: {', '.join(f'{t} on {self._port_of(t)}' for t in planned)})" if planned else ""))
                elif planned and not set(names) & set(planned):
                    who = ", ".join(f"{n} ({st})" for n, st in owners)
                    flag.append(f"{url} points to {who}, not the planned "
                                + ", ".join(f"{t} (port {self._port_of(t)})" for t in planned))
        return {"decision": "block" if block else "flag" if flag else "allow", "reasons": block or flag}

    def _port_of(self, module: str):
        return next((p for p, owners in self.port_module.items() if any(n == module for n, _ in owners)), "?")

    def _module_of_import(self, imp: str) -> str | None:
        parts = imp.split(".")
        for i in range(len(parts), 0, -1):
            m = self.pkg_module.get(".".join(parts[:i]))
            if m:
                return m
        return None

    def check(self, path: str, old: str, new: str) -> dict:
        a = self.check_path(path)
        if a["decision"] == "block":
            res = a
        else:
            b = self.check_content(a["path"], old, new)
            order = {"allow": 0, "flag": 1, "block": 2}
            decision = max(a["decision"], b["decision"], key=order.get)
            res = {"path": a["path"], "decision": decision, "reasons": a["reasons"] + b["reasons"]}
        self.decisions.append(res)
        return res
