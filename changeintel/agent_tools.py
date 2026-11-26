"""Restricted toolset for the implementation agent, served over MCP (stdio).

The agent runs as `claude -p --tools ""` (no built-in tools) with only these tools. Each tool is confined to
the run's worktree; every write goes through the ScopeGuard; builds and tests run the fixed Maven commands
here (never a free-form shell). Every call is written to the run's event log.

Run: python agent_tools.py   (env: CI_DATA_DIR, CI_RUN_ID)
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from changeintel.retrieval import Index  # noqa: E402
from changeintel.scope import ScopeGuard  # noqa: E402
from changeintel.store import Store  # noqa: E402
from changeintel.testrunner import classify, run_module_tests  # noqa: E402
from changeintel.workspace import Workspace, require_approved  # noqa: E402

TEXT_EXT = (".java", ".yml", ".yaml", ".properties", ".sql", ".xml", ".md")
MAX_CALLS = int(os.environ.get("CI_AGENT_MAX_TOOL_CALLS", "45"))   # ~$0.8 of a $1.0 cap: room to summarise


class Tools:
    def __init__(self, store: Store, run_id: str, runner=None, compiler=None):
        self.store, self.run_id = store, run_id
        run = store.get_run(run_id)
        require_approved(run)
        im = run["implementation"]
        self.ws = Workspace(Path(im["worktree"]), im["branch"], im["base_commit"])
        self.root = self.ws.path.resolve()
        self.g = store.load_graph()
        self.run = run
        self.guard = ScopeGuard(self.g, run)
        self.module = self.guard.module
        self.drift = sorted(self.guard.drift)
        self.baseline = run["implementation"]["baseline"]["modules"].get(self.module, {}).get("results", [])
        self.runner = runner or (lambda root, module, tests: run_module_tests(root, module, tests,
                                                                              java_home=os.environ.get("CI_JAVA_HOME")))
        self.compiler = compiler or self._mvn_compile
        self.calls = 0

    # ── plumbing ───────────────────────────────────────────────
    def _log(self, tool: str, message: str, **data) -> None:
        self.store.add_event(self.run_id, "implementation", "tool", f"{tool}: {message}", {"tool": tool, **data})

    def _budget(self) -> str | None:
        self.calls += 1
        if self.calls > MAX_CALLS:
            return f"Tool budget of {MAX_CALLS} calls is used up. Stop and give your final summary now."
        if self.calls == MAX_CALLS - 5:
            self._next_warning = f"(note: 5 tool calls left of {MAX_CALLS}; finish the current step, compile, then summarise)"
        return None

    def _resolve(self, path: str) -> Path | None:
        p = (self.root / path).resolve()
        return p if str(p).startswith(str(self.root) + os.sep) and ".git" not in p.relative_to(self.root).parts else None

    def _nodes_in(self, path: str) -> list[str]:
        return [c for c in self.g.children(f"file:{path}") if self.g.nodes[c].kind in ("class", "test")]

    def _restore_drift(self):
        self.ws.restore(self.drift)

    # ── tools ──────────────────────────────────────────────────
    def read_file(self, path: str, start_line: int = 1, max_lines: int = 300) -> str:
        if (b := self._budget()):
            return b
        p = self._resolve(path)
        if p is None or not p.is_file():
            return f"ERROR: {path} is not a file in the repository"
        lines = p.read_text(errors="replace").splitlines()
        start = max(start_line, 1)
        end = min(len(lines), start + min(max_lines, 400) - 1)
        self._log("read_file", path, path=path, lit=self._nodes_in(path))
        body = "\n".join(f"{i:5} {lines[i - 1]}" for i in range(start, end + 1))
        more = f"\n... ({len(lines) - end} more lines; call again with start_line={end + 1})" if end < len(lines) else ""
        return f"{path} ({len(lines)} lines)\n{body}{more}"

    def search_code(self, pattern: str, module: str | None = None, max_results: int = 40) -> str:
        if (b := self._budget()):
            return b
        try:
            rx = re.compile(pattern)
        except re.error as e:
            return f"ERROR: bad regex: {e}"
        files = subprocess.run(["git", "-C", str(self.root), "ls-files", "--cached", "--others", "--exclude-standard"],
                               capture_output=True, text=True).stdout.split()
        hits = []
        for f in files:
            if not f.endswith(TEXT_EXT) or "/src/generated/" in f or (module and not f.startswith(module + "/")):
                continue
            for i, line in enumerate((self.root / f).read_text(errors="replace").splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{f}:{i}: {line.strip()[:160]}")
                    if len(hits) >= min(max_results, 80):
                        break
            if len(hits) >= min(max_results, 80):
                break
        self._log("search_code", f"/{pattern}/ → {len(hits)} hit(s)", pattern=pattern)
        return "\n".join(hits) or "no matches"

    def search_graph(self, query: str, limit: int = 15) -> str:
        if (b := self._budget()):
            return b
        res = Index(self.g).search([query], limit=min(limit, 30))
        self._log("search_graph", f"{query} → {len(res)} node(s)", lit=[r["id"] for r in res[:10]])
        return "\n".join(f"{r['kind']:9} {r['name']}  [{r['module']}]  {self.g.nodes[r['id']].file or ''}" for r in res) or "no matches"

    def apply_patch(self, path: str, old_text: str, new_text: str) -> str:
        """Replace exactly one occurrence of old_text with new_text in path; empty old_text creates a new file."""
        if (b := self._budget()):
            return b
        p = self._resolve(path)
        rel = path if p is None else str(p.relative_to(self.root))
        exists = p is not None and p.exists()
        old_content = p.read_text() if exists else ""
        if exists and old_text == "":
            return f"ERROR: {rel} already exists; pass the exact text to replace"
        if not exists and old_text != "":
            return f"ERROR: {rel} does not exist; to create it pass old_text=\"\""
        if exists:
            n = old_content.count(old_text)
            if n != 1:
                return f"ERROR: old_text occurs {n} times in {rel}; it must match exactly once (include more context)"
            new_content = old_content.replace(old_text, new_text, 1)
        else:
            new_content = new_text
        verdict = self.guard.check(rel, old_content, new_content)
        self._log("apply_patch", f"{rel} → {verdict['decision']}" + (f" ({'; '.join(verdict['reasons'])})" if verdict["reasons"] else ""),
                  path=rel, decision=verdict["decision"], reasons=verdict["reasons"], created=not exists,
                  lit=self._nodes_in(rel))
        if verdict["decision"] == "block":
            return f"BLOCKED by the scope guard: {'; '.join(verdict['reasons'])}. Do not retry this change."
        if p is None:
            return "ERROR: invalid path"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(new_content)
        note = f" (flagged for human review: {'; '.join(verdict['reasons'])})" if verdict["decision"] == "flag" else ""
        return f"OK: {'created' if not exists else 'updated'} {rel}{note}"

    def _mvn_compile(self, root: Path, module: str) -> tuple[int, str]:
        from changeintel.testrunner import java_env
        p = subprocess.run(["mvn", "-B", "-q", "-o", "-pl", module, "-am", "test-compile", "-Dmaven.test.skip=false",
                            "-DskipTests=false"], cwd=root, capture_output=True, text=True, timeout=900,
                           env=java_env(os.environ.get("CI_JAVA_HOME")))
        return p.returncode, p.stdout + p.stderr

    def compile(self) -> str:
        if (b := self._budget()):
            return b
        rc, out = self.compiler(self.root, self.module)
        self._restore_drift()
        errors = [l for l in out.splitlines() if "[ERROR]" in l and (".java" in l or "COMPILATION" in l)][:25]
        self._log("compile", "ok" if rc == 0 else f"failed ({len(errors)} error line(s))", ok=rc == 0)
        return "BUILD OK" if rc == 0 else "BUILD FAILED\n" + ("\n".join(errors) or out[-3000:])

    def run_tests(self, test_classes: list[str]) -> str:
        """Run the given test classes (simple names) in the module being changed and compare with the baseline."""
        if (b := self._budget()):
            return b
        names = [re.sub(r"[^\w*]", "", t) for t in test_classes][:12]
        res = self.runner(self.root, self.module, names or None)
        self._restore_drift()
        if res["summary"].get("build_error") and not res["results"]:
            self._log("run_tests", "build failed", tests=names, ok=False)
            return "BUILD FAILED\n" + res["summary"]["build_error"][:3000]
        c = classify(self.baseline, res["results"])
        k = c["counts"]
        self._log("run_tests", f"{', '.join(names) or 'module'}: {k['passed'] + k['fixed']} passed, {c['blocking']} new failure(s), "
                  f"{k['preexisting']} pre-existing", tests=names, counts=k, blocking=c["blocking"])
        lines = [f"passed {k['passed'] + k['fixed']}, new failures {c['blocking']}, pre-existing failures {k['preexisting']} "
                 f"(not yours; do not fix), environment {k['environment']}"]
        for kind in ("regression", "new_test", "changed"):
            for r in c[kind][:8]:
                lines.append(f"[{kind}] {r['class']}.{r['name']}: {(r.get('message') or '')[:300]}")
        return "\n".join(lines)

    def git_diff(self) -> str:
        if (b := self._budget()):
            return b
        files = [f for f in self.ws.changed_files() if f not in self.drift]
        d = self.ws.diff(files) if files else ""
        self._log("git_diff", f"{len(files)} file(s) changed", files=files)
        return (d[:15000] + ("\n... (truncated)" if len(d) > 15000 else "")) or "no changes"


def _with_warning(t: "Tools", fn):
    import functools

    @functools.wraps(fn)
    def wrapped(*a, **kw):
        out = fn(*a, **kw)
        w = getattr(t, "_next_warning", None)
        if w:
            t._next_warning = None
            out = f"{out}\n{w}"
        return out
    return wrapped


def serve() -> None:
    from mcp.server.fastmcp import FastMCP
    store = Store(Path(os.environ["CI_DATA_DIR"]) / "changeintel.db")
    t = Tools(store, os.environ["CI_RUN_ID"])
    m = FastMCP("ci")
    m.tool()(_with_warning(t, t.read_file))
    m.tool()(_with_warning(t, t.search_code))
    m.tool()(_with_warning(t, t.search_graph))
    m.tool()(_with_warning(t, t.apply_patch))
    m.tool()(_with_warning(t, t.compile))
    m.tool()(_with_warning(t, t.run_tests))
    m.tool()(_with_warning(t, t.git_diff))
    m.run()


if __name__ == "__main__":
    serve()
