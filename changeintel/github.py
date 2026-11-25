"""GitHub adapter: local clone management, diffs, history and links back to github.com."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path


class GitError(RuntimeError):
    pass


def git(repo: Path, *args: str, check: bool = True) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and p.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout


class GitHubRepo:
    def __init__(self, url: str, workdir: Path, branch: str = "main"):
        self.url = url.removesuffix(".git")
        m = re.search(r"github\.com[/:]([^/]+)/([^/]+)$", self.url)
        if not m:
            raise ValueError(f"not a GitHub URL: {url}")
        self.owner, self.name = m.group(1), m.group(2)
        self.branch = branch
        self.path = workdir / self.name

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.name}"

    def sync(self) -> str:
        """Clone or fast-forward the default branch; returns HEAD sha."""
        if not (self.path / ".git").exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "clone", "-q", "--branch", self.branch, self.url + ".git", str(self.path)],
                           check=True, capture_output=True, text=True)
        else:
            git(self.path, "fetch", "-q", "origin", self.branch)
            git(self.path, "checkout", "-q", self.branch)
            git(self.path, "merge", "-q", "--ff-only", f"origin/{self.branch}")
        return self.head()

    def head(self, ref: str = "HEAD") -> str:
        return git(self.path, "rev-parse", ref).strip()

    def tracked_files(self, ref: str | None = None) -> list[str]:
        if ref:
            return [l for l in git(self.path, "ls-tree", "-r", "--name-only", ref).splitlines() if l]
        return [l for l in git(self.path, "ls-files").splitlines() if l]

    def changed_files(self, old: str, new: str) -> list[tuple[str, str]]:
        out = []
        for line in git(self.path, "diff", "--name-status", "-M", old, new).splitlines():
            parts = line.split("\t")
            out.append((parts[0][0], parts[-1]))
            if parts[0].startswith("R"):
                out.append(("D", parts[1]))
        return out

    def log(self, limit: int = 100) -> list[dict]:
        raw = git(self.path, "log", f"-{limit}", "--name-only", "--format=\x1e%H\x1f%an\x1f%aI\x1f%s")
        commits = []
        for block in raw.split("\x1e")[1:]:
            head, *files = block.strip("\n").split("\n")
            sha, author, date, subject = head.split("\x1f")
            commits.append({"sha": sha, "author": author, "date": date, "subject": subject,
                            "files": [f for f in files if f.strip()]})
        return commits

    def blob_url(self, path: str, sha: str | None = None, line: int | None = None) -> str:
        u = f"{self.url}/blob/{sha or self.branch}/{path}"
        return u + (f"#L{line}" if line else "")

    def commit_url(self, sha: str) -> str:
        return f"{self.url}/commit/{sha}"
