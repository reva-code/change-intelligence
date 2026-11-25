"""Per-run git worktree on a dedicated branch.

The service's base clone is never modified: each approved run gets its own worktree created from the exact
commit the analysis used. Creating one is refused unless the run's analysis gate is approved.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .github import GitError, git


class NotApproved(PermissionError):
    pass


def require_approved(run: dict) -> None:
    gate = next((g for g in run.get("gates", []) if g["gate"] == "analysis"), None)
    if not gate or gate.get("status") != "approved":
        raise NotApproved(f"run {run.get('id')}: the analysis has not been approved; no code may be changed")


def branch_name(run: dict) -> str:
    title = (run.get("title") or "change").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", title).strip("-")[:40].rstrip("-")
    return f"change-intel/{run['ticket_id']}-{slug}-{run['id'][:6]}"


@dataclass
class Workspace:
    path: Path
    branch: str
    base_commit: str

    def head(self) -> str:
        return git(self.path, "rev-parse", "HEAD").strip()

    def changed_files(self, include_untracked: bool = True) -> list[str]:
        out = set(git(self.path, "diff", "--name-only", self.base_commit).split())
        if include_untracked:
            out |= set(git(self.path, "ls-files", "--others", "--exclude-standard").split())
        return sorted(out)

    def diff(self, paths: list[str] | None = None) -> str:
        git(self.path, "add", "-N", "--", *(paths or ["."]))  # make new files visible to diff
        return git(self.path, "diff", self.base_commit, "--", *(paths or ["."]))

    def restore(self, paths: list[str]) -> None:
        if paths:
            git(self.path, "checkout", "-q", self.base_commit, "--", *paths)


def create(base_repo: Path, worktrees: Path, run: dict) -> Workspace:
    """Create (or reuse) the worktree for an approved run."""
    require_approved(run)
    base_commit = (run.get("snapshot") or {}).get("commit")
    if not base_commit:
        raise ValueError("run has no analysed commit")
    branch = branch_name(run)
    path = worktrees / run["id"]
    if (path / ".git").exists():
        current = git(path, "rev-parse", "--abbrev-ref", "HEAD").strip()
        if current != branch:
            raise GitError(f"worktree {path} is on {current}, expected {branch}")
        return Workspace(path, branch, base_commit)
    worktrees.mkdir(parents=True, exist_ok=True)
    git(base_repo, "worktree", "prune")
    exists = subprocess.run(["git", "-C", str(base_repo), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
                            capture_output=True).returncode == 0
    if exists:
        git(base_repo, "worktree", "add", "-q", str(path), branch)
    else:
        git(base_repo, "worktree", "add", "-q", "-b", branch, str(path), base_commit)
    return Workspace(path, branch, base_commit)


def remove(base_repo: Path, ws: Workspace, delete_branch: bool = False) -> None:
    subprocess.run(["git", "-C", str(base_repo), "worktree", "remove", "--force", str(ws.path)], capture_output=True)
    if ws.path.exists():
        shutil.rmtree(ws.path, ignore_errors=True)
    if delete_branch:
        subprocess.run(["git", "-C", str(base_repo), "branch", "-D", ws.branch], capture_output=True)
