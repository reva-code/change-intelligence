"""Azure DevOps Boards adapter (REST API 7.1).

Auth, in order: AZURE_DEVOPS_PAT env var (Basic auth), else an Entra ID token from the signed-in
az CLI (`az account get-access-token --resource <Azure DevOps app id>`).
"""
from __future__ import annotations

import base64
import html
import json
import os
import re
import subprocess
import time
from pathlib import Path

import httpx
from urllib.parse import quote

ADO_RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"  # Azure DevOps first-party app id
API = "7.1"


class AzureAuthError(RuntimeError):
    pass


def html_to_text(s: str | None) -> str:
    if not s:
        return ""
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</h\d>", "\n", s)
    s = re.sub(r"(?i)<li[^>]*>", "- ", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def text_to_html(s: str) -> str:
    out, in_list = [], False
    for line in s.splitlines():
        if line.strip().startswith(("- ", "* ")):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{html.escape(line.strip()[2:])}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        out.append(f"<p>{html.escape(line)}</p>" if line.strip() else "")
    if in_list:
        out.append("</ul>")
    return "".join(out)


class AzureBoards:
    def __init__(self, org_url: str, project: str, pat: str | None = None):
        self.org_url = org_url.rstrip("/")
        self.project = project
        self.pat = pat if pat is not None else os.environ.get("AZURE_DEVOPS_PAT")
        self._token: tuple[str, float] | None = None

    # ── auth ───────────────────────────────────────────────────
    def _auth_header(self) -> dict:
        if self.pat:
            return {"Authorization": "Basic " + base64.b64encode(f":{self.pat}".encode()).decode()}
        if self._token and self._token[1] > time.time() + 60:
            return {"Authorization": f"Bearer {self._token[0]}"}
        p = subprocess.run(["az", "account", "get-access-token", "--resource", ADO_RESOURCE, "-o", "json"],
                           capture_output=True, text=True)
        if p.returncode != 0:
            msg = p.stderr.strip().splitlines()[0] if p.stderr.strip() else "az CLI failed"
            raise AzureAuthError(f"No Azure DevOps credentials: set AZURE_DEVOPS_PAT or run `az login`. ({msg[:200]})")
        d = json.loads(p.stdout)
        self._token = (d["accessToken"], float(d.get("expires_on") or time.time() + 1800))
        return {"Authorization": f"Bearer {self._token[0]}"}

    def _req(self, method: str, url: str, **kw) -> dict:
        headers = {**self._auth_header(), "Accept": "application/json", **kw.pop("headers", {})}
        r = httpx.request(method, url, headers=headers, timeout=30, follow_redirects=False, **kw)
        if r.status_code in (203, 302, 401):
            raise AzureAuthError(f"Azure DevOps rejected the credentials (HTTP {r.status_code}).")
        if r.status_code >= 400:
            raise RuntimeError(f"Azure DevOps {method} {url.split('?')[0]} -> {r.status_code}: {r.text[:300]}")
        return r.json() if r.content else {}

    @property
    def _proj(self) -> str:
        return f"{self.org_url}/{quote(self.project)}"

    # ── reads ──────────────────────────────────────────────────
    def whoami(self) -> dict:
        return self._req("GET", f"{self.org_url}/_apis/connectionData")

    def projects(self) -> list[str]:
        return [p["name"] for p in self._req("GET", f"{self.org_url}/_apis/projects?api-version={API}")["value"]]

    def query(self, wiql: str, top: int = 50) -> list[int]:
        d = self._req("POST", f"{self._proj}/_apis/wit/wiql?$top={top}&api-version={API}", json={"query": wiql})
        return [w["id"] for w in d.get("workItems", [])]

    def list_items(self, top: int = 50, tag: str | None = None) -> list[dict]:
        cond = f" AND [System.Tags] CONTAINS '{tag.replace(chr(39), '')}'" if tag else ""
        ids = self.query("SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project"
                         f"{cond} ORDER BY [System.ChangedDate] DESC", top)
        if not ids:
            return []
        d = self._req("GET", f"{self.org_url}/_apis/wit/workitems?ids={','.join(map(str, ids[:200]))}&api-version={API}")
        return [self.normalize(w, []) for w in d.get("value", [])]

    def get(self, item_id: int) -> dict:
        w = self._req("GET", f"{self._proj}/_apis/wit/workitems/{item_id}?$expand=all&api-version={API}")
        try:
            c = self._req("GET", f"{self._proj}/_apis/wit/workItems/{item_id}/comments?api-version=7.1-preview.4")
            comments = c.get("comments", [])
        except RuntimeError:
            comments = []
        return self.normalize(w, comments)

    @staticmethod
    def normalize(w: dict, comments: list[dict]) -> dict:
        f = w.get("fields", {})
        rels = []
        for r in w.get("relations", []) or []:
            m = re.search(r"/workItems/(\d+)$", r.get("url", ""))
            rels.append({"type": r.get("attributes", {}).get("name") or r.get("rel"), "rel": r.get("rel"),
                         "id": int(m.group(1)) if m else None, "url": r.get("url")})
        person = lambda v: (v or {}).get("displayName") if isinstance(v, dict) else v
        return {
            "id": w["id"], "rev": w.get("rev"),
            "type": f.get("System.WorkItemType"), "title": f.get("System.Title"), "state": f.get("System.State"),
            "description": html_to_text(f.get("System.Description")),
            "acceptance_criteria": html_to_text(f.get("Microsoft.VSTS.Common.AcceptanceCriteria")),
            "priority": f.get("Microsoft.VSTS.Common.Priority"),
            "tags": [t.strip() for t in (f.get("System.Tags") or "").split(";") if t.strip()],
            "area": f.get("System.AreaPath"), "iteration": f.get("System.IterationPath"),
            "assigned_to": person(f.get("System.AssignedTo")), "created_by": person(f.get("System.CreatedBy")),
            "created": f.get("System.CreatedDate"), "changed": f.get("System.ChangedDate"),
            "relations": rels,
            "related_ids": [r["id"] for r in rels if r["id"]],
            "comments": [{"author": person(c.get("createdBy")), "date": c.get("createdDate"),
                          "text": html_to_text(c.get("text"))} for c in comments],
            "url": (w.get("_links", {}).get("html", {}) or {}).get("href"),
        }

    # ── writes (callers gate these behind human approval) ─────
    def create(self, wtype: str, title: str, description: str, acceptance: str | None = None,
               priority: int | None = None, tags: list[str] | None = None) -> dict:
        ops = [{"op": "add", "path": "/fields/System.Title", "value": title},
               {"op": "add", "path": "/fields/System.Description", "value": text_to_html(description)}]
        if acceptance:
            ops.append({"op": "add", "path": "/fields/Microsoft.VSTS.Common.AcceptanceCriteria", "value": text_to_html(acceptance)})
        if priority:
            ops.append({"op": "add", "path": "/fields/Microsoft.VSTS.Common.Priority", "value": priority})
        if tags:
            ops.append({"op": "add", "path": "/fields/System.Tags", "value": "; ".join(tags)})
        w = self._req("POST", f"{self._proj}/_apis/wit/workitems/${wtype.replace(' ', '%20')}?api-version={API}",
                      content=json.dumps(ops), headers={"Content-Type": "application/json-patch+json"})
        return self.normalize(w, [])

    def update_last_comment(self, item_id: int, text_html: str) -> dict:
        c = self._req("GET", f"{self._proj}/_apis/wit/workItems/{item_id}/comments?api-version=7.1-preview.4")
        cid = max(x["id"] for x in c["comments"])
        return self._req("PATCH", f"{self._proj}/_apis/wit/workItems/{item_id}/comments/{cid}?api-version=7.1-preview.4",
                         json={"text": text_html})

    def comment(self, item_id: int, text_html: str) -> dict:
        return self._req("POST", f"{self._proj}/_apis/wit/workItems/{item_id}/comments?api-version=7.1-preview.4",
                         json={"text": text_html})


class FixtureBoards:
    """Offline stand-in used by tests (and when explicitly configured)."""

    def __init__(self, path: Path):
        self.path = path

    def _items(self) -> list[dict]:
        return json.loads(self.path.read_text()) if self.path.exists() else []

    def list_items(self, top: int = 50, tag: str | None = None) -> list[dict]:
        return [i for i in self._items() if not tag or tag in i.get("tags", [])][:top]

    def get(self, item_id: int) -> dict:
        for i in self._items():
            if i["id"] == item_id:
                return i
        raise KeyError(item_id)

    def comment(self, item_id: int, text_html: str) -> dict:
        return {"id": 0, "text": text_html}
