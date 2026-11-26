"""What does the repository's own CI say? Status of the base commit and the JDK the CI builds with."""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

from .store import Store

TTL = 3600


def _gh(*args: str) -> tuple[int, str]:
    p = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
    return p.returncode, p.stdout


def fetch_ci_status(slug: str, sha: str, branch: str = "main") -> dict:
    """GitHub Actions result for `sha` (falls back to the latest run on `branch`), with the failing log lines."""
    rc, out = _gh("run", "list", "--repo", slug, "--commit", sha, "--limit", "5", "--json", "databaseId,name,conclusion,status,url,headSha")
    runs = json.loads(out or "[]") if rc == 0 else []
    source = "commit"
    if not runs:
        rc, out = _gh("run", "list", "--repo", slug, "--branch", branch, "--event", "push", "--limit", "1",
                      "--json", "databaseId,name,conclusion,status,url,headSha")
        runs = json.loads(out or "[]") if rc == 0 else []
        source = f"latest {branch} run"
    if not runs:
        return {"state": "unknown", "source": source, "runs": [], "errors": [], "commit": sha}
    failed = [r for r in runs if r.get("conclusion") == "failure"]
    errors: list[str] = []
    for r in failed[:1]:
        rc, log = _gh("run", "view", str(r["databaseId"]), "--repo", slug, "--log-failed")
        if rc == 0 and log:
            for line in log.splitlines():
                m = re.search(r"\[ERROR\]\s+(.*)$", line)
                if m and m.group(1).strip() and not m.group(1).startswith(("To see", "Re-run", "For more", "->", "After correcting")):
                    errors.append(m.group(1).strip()[:300])
                if len(errors) >= 4:
                    break
        if not errors:
            errors = ["(failure log no longer available)"]
    state = "failure" if failed else ("success" if all(r.get("conclusion") == "success" for r in runs) else "pending")
    return {"state": state, "source": source, "commit": sha, "errors": errors,
            "runs": [{"name": r["name"], "conclusion": r.get("conclusion"), "url": r.get("url")} for r in runs]}


def ci_status(store: Store, slug: str, sha: str, fetch=fetch_ci_status) -> dict:
    key = f"ci:{slug}:{sha}"
    hit = store.cache_get(key)
    if hit and time.time() - hit["created_at"] < TTL:
        return hit["output"]
    try:
        res = fetch(slug, sha)
    except Exception as e:  # network/auth problems must not break analysis
        res = {"state": "unknown", "errors": [f"could not read CI status: {e}"], "runs": [], "commit": sha}
    store.cache_put(key, "ci_status", "", res, {})
    return res


def ci_java_version(g) -> str | None:
    for n in g.nodes.values():
        if n.kind == "ci" and n.attrs.get("java_versions"):
            return str(n.attrs["java_versions"][0])
    return None


def local_jdk(version: str | None) -> str | None:
    """JAVA_HOME of a locally installed JDK with that major version (Homebrew or macOS java_home)."""
    if not version:
        return None
    for c in (f"/opt/homebrew/opt/openjdk@{version}/libexec/openjdk.jdk/Contents/Home",
              f"/usr/local/opt/openjdk@{version}/libexec/openjdk.jdk/Contents/Home", f"/usr/lib/jvm/java-{version}-openjdk"):
        if Path(c, "bin", "java").exists():
            return c
    p = subprocess.run(["/usr/libexec/java_home", "-v", version], capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else None


def ci_summary(st: dict) -> str:
    if st.get("state") != "failure":
        return ""
    return f"CI is already failing ({st.get('source')}): " + (st["errors"][0] if st.get("errors") else "see the CI run")
