"""Verified, deterministic facts about modules, handed to the plan stage so the LLM does not have to
guess (or ask a reviewer) about things the graph already knows."""
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from .retrieval import snippet
from .store import Graph

CLIENT_TYPES = ("RestTemplate", "WebClient", "RestClient", "FeignClient")


def _classes(g: Graph, module: str):
    return [n for n in g.nodes.values() if n.kind == "class" and n.module == module and not n.attrs.get("generated")]


def migrations(g: Graph, module: str) -> dict:
    files = sorted(n.file for n in g.nodes.values() if n.kind == "file" and n.module == module
                   and n.attrs.get("role") == "migration")
    versions = [int(m.group(1)) for f in files if (m := re.match(r"V(\d+)__", PurePosixPath(f).name))]
    mod = g.nodes.get(f"module:{module}")
    if versions:
        nxt = max(versions) + 1
        d = str(PurePosixPath(files[0]).parent)
        return {"tool": "Flyway", "files": [PurePosixPath(f).name for f in files], "directory": d,
                "next_file": f"{d}/V{nxt}__<description>.sql"}
    return {"tool": None, "files": [], "ddl_auto": mod.attrs.get("ddl_auto") if mod else None,
            "note": "no migration files; schema comes from hibernate ddl-auto"}


def module_facts(g: Graph, repo_root: Path, module: str) -> dict:
    cls = _classes(g, module)
    app = next((c for c in cls if c.attrs.get("stereotype") == "application"), None)
    enabled = sorted({a for c in cls for a in c.attrs.get("annotations", []) if a.startswith("Enable")})
    handlers = []
    for c in cls:
        if c.attrs.get("stereotype") == "exception-handler" and c.file:
            handlers.append({"class": c.name, "file": c.file,
                             "source": snippet(repo_root, c.file, c.line_start or 1, c.line_end or 1, 70)})
    error_types = sorted(c.name for c in cls if re.search(r"Error(Dto|Representation)?$|Exception$", c.name))
    clients = []
    for c in cls:
        for m in g.children(c.id):
            n = g.nodes[m]
            if n.kind == "method" and any(t in (n.attrs.get("returns") or "") for t in CLIENT_TYPES):
                clients.append(f"{c.name}.{n.attrs.get('method')}() returns {n.attrs.get('returns')}")
    url_config = {n.name: n.attrs.get("value") for n in g.nodes.values() if n.kind == "config" and n.module == module}
    return {
        "module": module,
        "application_class": {"name": app.name, "file": app.file, "annotations": app.attrs.get("annotations")} if app else None,
        "enabled_features": enabled,
        "scheduling_enabled": "EnableScheduling" in enabled,
        "async_enabled": "EnableAsync" in enabled,
        "migrations": migrations(g, module),
        "exception_handlers": handlers,
        "error_and_exception_types": error_types[:30],
        "http_client_beans": clients,
        "url_config_keys": url_config,
    }


def existing_callers(g: Graph, target_module: str) -> list[dict]:
    """How other services already call target_module: reuse their client + config pattern."""
    out = []
    for e in g.edges.values():
        if e.kind != "HTTP_CALLS":
            continue
        dst = g.nodes[e.dst]
        if (dst.module or dst.name) != target_module and e.dst != f"module:{target_module}":
            continue
        src = g.nodes[e.src]
        owner = g.parent(e.src)
        out.append({"caller": src.name, "caller_class_file": g.nodes[owner].file if owner else src.file,
                    "caller_module": src.module, "target": dst.name, "config_key": e.attrs.get("config_key"),
                    "path": e.attrs.get("path"), "matched_endpoint": not e.attrs.get("unmatched")})
    return out
