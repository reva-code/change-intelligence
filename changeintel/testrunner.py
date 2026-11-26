"""Run a module's Maven tests and parse Surefire reports.

The subscription-engine root POM sets skipTests/maven.test.skip=true, so both are overridden here.
Results are stored per commit so that later runs can separate pre-existing failures from new ones.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path

PROJECT_FRAME = re.compile(r"^\s*at ((?:com\.jio|com\.subscriptionengine|com\.apex|com\.ott|product_catalog_service|x\.)[\w.$]+)\(")
ENVIRONMENT = re.compile(
    r"Could not find a valid Docker environment|DockerClientProviderStrategy|Testcontainers|Connection refused|"
    r"UnknownHostException|Address already in use|OutOfMemoryError|No space left on device|"
    r"Failed to load ApplicationContext.*(Docker|connect)|timed out after", re.I)


def normalize_message(msg: str | None) -> str:
    m = (msg or "").strip().splitlines()[0] if msg else ""
    m = re.sub(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", "<uuid>", m, flags=re.I)
    m = re.sub(r"\b0x[0-9a-f]+\b|@[0-9a-f]{5,}\b", "<hex>", m, flags=re.I)
    m = re.sub(r"\d+", "#", m)
    return m[:200]


def fingerprint(r: dict) -> str | None:
    """Stable identity of a failure: test + exception type + normalized message + first project frame."""
    if r["status"] not in ("failed", "error"):
        return None
    key = "|".join([r["class"] or "", r["name"] or "", r.get("failure_type") or "", normalize_message(r.get("message")),
                    r.get("frame") or ""])
    return hashlib.sha1(key.encode()).hexdigest()[:16]


def java_env(java_home: str | None) -> dict | None:
    import os
    if not java_home:
        return None
    return {**os.environ, "JAVA_HOME": java_home, "PATH": f"{java_home}/bin:{os.environ.get('PATH', '')}"}


def run_module_tests(repo_root: Path, module: str, tests: list[str] | None = None, timeout: int = 900,
                     java_home: str | None = None) -> dict:
    reports = repo_root / module / "target" / "surefire-reports"
    if reports.exists():
        shutil.rmtree(reports)
    cmd = ["mvn", "-B", "-q", "-pl", module, "-am", "test", "-Dmaven.test.skip=false", "-DskipTests=false",
           "-Dsurefire.failIfNoSpecifiedTests=false", "-DfailIfNoTests=false"]
    if tests:
        cmd.append("-Dtest=" + ",".join(tests))
    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=repo_root, capture_output=True, text=True, timeout=timeout, env=java_env(java_home))
        rc, out = p.returncode, p.stdout + p.stderr
    except subprocess.TimeoutExpired as e:
        rc, out = -1, f"timeout after {timeout}s\n{(e.stdout or b'')[-4000:]!r}"
    results = parse_reports(reports)
    summary = {
        "total": len(results),
        "passed": sum(r["status"] == "passed" for r in results),
        "failed": sum(r["status"] == "failed" for r in results),
        "errors": sum(r["status"] == "error" for r in results),
        "skipped": sum(r["status"] == "skipped" for r in results),
        "exit_code": rc, "duration_s": round(time.time() - t0, 1), "command": " ".join(cmd),
    }
    compile_error = rc != 0 and not results
    if compile_error:
        summary["build_error"] = _tail_errors(out)
    return {"summary": summary, "results": results}


def _tail_errors(out: str) -> str:
    lines = [l for l in out.splitlines() if "[ERROR]" in l or "error:" in l]
    return "\n".join(lines[:40]) or out[-3000:]


def parse_reports(reports: Path) -> list[dict]:
    results = []
    if not reports.exists():
        return results
    for xml in sorted(reports.glob("TEST-*.xml")):
        try:
            root = ET.parse(xml).getroot()
        except ET.ParseError:
            continue
        for tc in root.iter("testcase"):
            status, message, ftype, frame, env = "passed", None, None, None, False
            for tag, st in (("failure", "failed"), ("error", "error"), ("skipped", "skipped")):
                el = tc.find(tag)
                if el is not None:
                    status = st
                    message = (el.get("message") or (el.text or "")).strip()[:600]
                    ftype = el.get("type")
                    trace = el.text or ""
                    frames = [m.group(1) for line in trace.splitlines() if (m := PROJECT_FRAME.match(line))]
                    prod = [f for f in frames if not re.search(r"(Test|IT|Tests)\.[\w$]+$", f)]
                    frame = (prod or frames or [None])[0]
                    env = bool(ENVIRONMENT.search(f"{message}\n{trace[:4000]}"))
                    break
            r = {"class": tc.get("classname"), "name": tc.get("name"), "status": status,
                 "time": float(tc.get("time") or 0), "message": message, "failure_type": ftype, "frame": frame,
                 "environment": env}
            r["fingerprint"] = fingerprint(r)
            results.append(r)
    return results


def classify(baseline: list[dict], current: list[dict]) -> dict:
    """Compare a run's test results against the baseline captured before any change.

    preexisting  failed before with the same fingerprint (not caused by the change)
    changed      failed before, fails now differently (needs a look: the change may have altered it)
    regression   passed (or did not fail) before, fails now
    new_test     a test that did not exist in the baseline and fails
    inherited    a NEW test that fails with the same signature (exception type + normalized message) as
                 pre-existing failures in the same test class: it inherits a broken fixture/setup that was
                 already failing before the change. Shown to the reviewer, not blocking.
    environment  infrastructure failure (Docker, network, OOM...), never attributed to the change
    fixed        failed before, passes now
    """
    key = lambda r: (r["class"], r["name"])
    sig = lambda r: (r["class"], r.get("failure_type") or "", normalize_message(r.get("message")))
    base = {key(r): r for r in baseline}
    # only real signatures count: an empty message/type would match anything
    broken_sigs = {sig(r) for r in baseline if r["status"] in ("failed", "error") and sig(r)[2]}
    out = {k: [] for k in ("preexisting", "changed", "regression", "new_test", "inherited", "environment", "fixed",
                           "passed", "skipped")}
    for r in current:
        b = base.get(key(r))
        bad = r["status"] in ("failed", "error")
        if r["status"] == "skipped":
            out["skipped"].append(r)
        elif not bad:
            out["fixed" if b and b["status"] in ("failed", "error") else "passed"].append(r)
        elif r.get("environment"):
            out["environment"].append(r)
        elif b is None:
            out["inherited" if sig(r)[2] and sig(r) in broken_sigs else "new_test"].append(r)
        elif b["status"] in ("failed", "error"):
            out["preexisting" if b.get("fingerprint") == r.get("fingerprint") else "changed"].append(r)
        else:
            out["regression"].append(r)
    out["counts"] = {k: len(v) for k, v in out.items()}
    out["blocking"] = out["counts"]["regression"] + out["counts"]["new_test"] + out["counts"]["changed"]
    return out


def summarize(results: list[dict]) -> dict:
    return {"total": len(results),
            "passed": sum(r["status"] == "passed" for r in results),
            "failed": sum(r["status"] == "failed" for r in results),
            "errors": sum(r["status"] == "error" for r in results),
            "skipped": sum(r["status"] == "skipped" for r in results),
            "environment": sum(bool(r.get("environment")) for r in results)}


def compare(baseline: list[dict], current: list[dict]) -> dict:
    """Classify current failures as new regressions vs pre-existing."""
    key = lambda r: (r["class"], r["name"])
    base = {key(r): r["status"] for r in baseline}
    out = {"new_failures": [], "preexisting_failures": [], "fixed": [], "new_tests": []}
    for r in current:
        k, bad = key(r), r["status"] in ("failed", "error")
        if k not in base:
            out["new_tests"].append(r)
            if bad:
                out["new_failures"].append(r)
        elif bad and base[k] in ("failed", "error"):
            out["preexisting_failures"].append(r)
        elif bad:
            out["new_failures"].append(r)
        elif base[k] in ("failed", "error"):
            out["fixed"].append(r)
    return out
