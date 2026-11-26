"""Commit, push and open a pull request; render the PR body and the work-item update.

Pushing uses the gh CLI's credential helper (the user's GitHub login). Nothing here runs unless the run is
verified (no unresolved new failures, no blocked scope findings).
"""
from __future__ import annotations

import html
import json
import subprocess
import time
from pathlib import Path

from .github import git
from .workspace import Workspace


class Publisher:
    def __init__(self, repo_slug: str, base_branch: str = "main"):
        self.repo_slug, self.base_branch = repo_slug, base_branch

    def commit(self, ws: Workspace, files: list[str], message: str) -> str:
        git(ws.path, "add", "--", *files)
        staged = git(ws.path, "diff", "--cached", "--name-only").split()
        if not staged:
            raise RuntimeError("nothing to commit")
        git(ws.path, "commit", "-q", "-m", message)
        return git(ws.path, "rev-parse", "HEAD").strip()

    def push(self, ws: Workspace) -> None:
        p = subprocess.run(["git", "-C", str(ws.path), "-c", "credential.helper=", "-c",
                            "credential.helper=!gh auth git-credential", "push", "-q", "-u", "origin", ws.branch],
                           capture_output=True, text=True)
        if p.returncode != 0:
            raise RuntimeError(f"push failed: {p.stderr.strip()[-400:]}")

    def existing_pr(self, ws: Workspace) -> dict | None:
        p = subprocess.run(["gh", "pr", "list", "--repo", self.repo_slug, "--head", ws.branch, "--state", "open",
                            "--json", "number,url"], capture_output=True, text=True)
        prs = json.loads(p.stdout or "[]") if p.returncode == 0 else []
        return prs[0] if prs else None

    def open_pr(self, ws: Workspace, title: str, body: str) -> dict:
        existing = self.existing_pr(ws)
        if existing:   # a previous attempt created it (e.g. the API errored after creating)
            return {"url": existing["url"], "number": existing["number"], "reused": True}
        for attempt in range(2):
            p = subprocess.run(["gh", "pr", "create", "--repo", self.repo_slug, "--base", self.base_branch, "--head",
                                ws.branch, "--title", title, "--body-file", "-"], input=body, capture_output=True, text=True)
            if p.returncode == 0:
                break
            existing = self.existing_pr(ws)
            if existing:
                return {"url": existing["url"], "number": existing["number"], "reused": True}
            if attempt == 0 and ("GraphQL" in p.stderr or "502" in p.stderr or "timeout" in p.stderr.lower()):
                time.sleep(5)
                continue
            raise RuntimeError(f"gh pr create failed: {p.stderr.strip()[-400:]}")
        url = p.stdout.strip().splitlines()[-1]
        number = int(url.rstrip("/").split("/")[-1]) if url.rstrip("/").split("/")[-1].isdigit() else None
        return {"url": url, "number": number}


def commit_message(run: dict) -> str:
    im = run["implementation"]
    title = run["title"] or "change"
    lines = [f"feat: {title[0].lower() + title[1:]}"[:72], "",
             f"Implements the approved plan for Azure DevOps work item #{run['ticket_id']} "
             f"(steps {', '.join(map(str, im['slice']['steps']))} in {im['slice']['module']}).", ""]
    if im["slice"]["deferred"]:
        lines.append("Deferred to follow-ups: " + "; ".join(f"step {d['n']} {d['title']}" for d in im["slice"]["deferred"]))
        lines.append("")
    lines.append(f"AB#{run['ticket_id']}")
    return "\n".join(lines)


def _counts_line(c: dict) -> str:
    return (f"{c.get('passed', 0) + c.get('fixed', 0)} passed · {c.get('regression', 0)} regressions · "
            f"{c.get('new_test', 0)} new-test failures · {c.get('preexisting', 0)} pre-existing failures · "
            f"{c.get('inherited', 0)} inherited from already-broken setups · {c.get('fixed', 0)} fixed · "
            f"{c.get('environment', 0)} environment")


def pr_body(run: dict, ticket_url: str | None) -> str:
    im = run["implementation"]
    sl, pva = im["slice"], im["planned_vs_actual"]
    rounds = im.get("test_rounds", [])
    final = rounds[-1] if rounds else {}
    base = im["baseline"]["modules"].get(sl["module"], {}).get("summary", {})
    risk = run.get("risk") or {}
    agent = im.get("agent", {}).get("result", {})
    out = [f"Implements Azure DevOps work item [#{run['ticket_id']}]({ticket_url or ''}): **{run['title']}**", "",
           "## Summary", agent.get("summary") or "", "",
           f"Scope: {len(sl['steps'])} of {len(run['plan']['steps'])} approved plan steps, all in `{sl['module']}`."]
    if sl["deferred"]:
        out += ["", "Deferred to follow-up work (other services):"]
        out += [f"- Step {d['n']}: {d['title']} ({', '.join(d['modules'])})" for d in sl["deferred"]]
    out += ["", "## Tests",
            f"- Baseline before the change (`{im['baseline']['commit'][:8]}`): {base.get('passed', 0)}/{base.get('total', 0)} "
            f"passing, {base.get('failed', 0) + base.get('errors', 0)} failing",
            f"- After the change: {_counts_line(final.get('counts', {}))}",
            f"- New tests: {len(im['actual']['tests_added'])}"]
    if final.get("fixed"):
        out.append(f"- Fixed as a side effect: {', '.join(final['fixed'][:10])}")
    out.append("- The pre-existing failures were already failing on `main` (matched by failure fingerprint); "
               "they are not caused by this change.")
    base_ci = im.get("base_ci") or run.get("base_ci") or {}
    if base_ci.get("state") == "failure":
        out.append(f"- **CI note:** the repository's CI was already failing before this change ({base_ci.get('source')}): "
                   f"`{(base_ci.get('errors') or ['see CI'])[0][:200]}`. A red CI check on this PR is expected until that is fixed.")
    jdk = im.get("jdk") or {}
    if jdk.get("ci") and not jdk.get("match"):
        out.append(f"- Tests ran on a different JDK than CI (CI uses JDK {jdk['ci']}, not installed locally).")
    for r in final.get("inherited", []):
        out.append(f"- New test `{r['class'].split('.')[-1]}.{r['name']}` fails the same way as the already-broken tests in "
                   f"its class ({r['message'][:120]}); it will pass once that setup is fixed.")
    if im.get("repairs"):
        out += ["", f"Automated repair attempts: {len(im['repairs'])}"]
        out += [f"- Attempt {r['attempt']}: {r['trigger']['reason']} → {r['result'].get('summary', '')[:200]}" for r in im["repairs"]]
    e, a = pva["expected"], pva["actual"]
    out += ["", "## Planned vs actual", "| | Files | Classes | Tests |", "|---|---|---|---|",
            f"| Expected | {e['files']} | {e['classes']} | {e['tests']} |", f"| Actual | {a['files']} | {a['classes']} | {a['tests']} |"]
    if pva["unexpected"]:
        out += ["", "Changes outside the plan:"] + [f"- `{u['file']}`: {u['explanation']}" for u in pva["unexpected"]]
    if pva["not_done"]:
        out += ["", "Planned but not done:"] + [f"- {n.get('file') or 'step ' + str(n.get('step'))}: {n['explanation']}"
                                               for n in pva["not_done"][:15]]
    flags = [f for f in im.get("scope_audit", {}).get("findings", []) if f["decision"] == "flag"]
    if flags:
        out += ["", "## Needs reviewer attention (scope guard)"] + [f"- `{f['path']}`: {'; '.join(f['reasons'])}" for f in flags]
    if risk:
        out += ["", "## Risk", f"**{risk['level']}** ({risk['score']}/100)"] + [f"- {r}" for r in risk.get("reasons", [])[:6]]
    out += ["", f"Branch `{im['branch']}` · analysed at `{im['base_commit'][:8]}` · approved by {run['gates'][0].get('decided_by')}"]
    return "\n".join(out)


def ticket_update_html(run: dict) -> str:
    im = run["implementation"]
    pr = im["pr"]
    final = (im.get("test_rounds") or [{}])[-1].get("counts", {})
    pva = im["planned_vs_actual"]
    e, a = pva["expected"], pva["actual"]
    deferred = "".join(f"<li>Step {d['n']}: {html.escape(d['title'])}</li>" for d in im["slice"]["deferred"])
    risk = run.get("risk") or {}
    return (f"<p><b>Implementation ready for review</b>: <a href=\"{pr['url']}\">pull request #{pr.get('number')}</a></p>"
            f"<p>{html.escape(im.get('agent', {}).get('result', {}).get('summary', ''))}</p>"
            f"<p>Branch <code>{html.escape(im['branch'])}</code> · commit <code>{im['commit'][:8]}</code></p>"
            f"<p>Tests: {html.escape(_counts_line(final))}</p>"
            f"<p>Risk: {risk.get('level')} ({risk.get('score')}/100)</p>"
            f"<p>Planned vs actual: expected {e['files']} files / {e['classes']} classes / {e['tests']} tests; "
            f"actual {a['files']} / {a['classes']} / {a['tests']}; {len(pva['unexpected'])} change(s) outside the plan</p>"
            + (f"<p>Deferred to follow-ups:</p><ul>{deferred}</ul>" if deferred else ""))
