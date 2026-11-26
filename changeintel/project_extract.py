"""Extractors for non-Java files: Maven POMs, Spring config, SQL migrations, CI workflows, README."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from urllib.parse import urlparse

import yaml

_NS = re.compile(r"\{.*?\}")


def _strip(tag: str) -> str:
    return _NS.sub("", tag)


def extract_pom(source: bytes) -> dict:
    text = source.decode("utf-8", "replace")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        return {"lang": "pom", "error": str(e)}

    def child(el, name):
        for c in el:
            if _strip(c.tag) == name:
                return c
        return None

    def txt(el, name):
        c = child(el, name) if el is not None else None
        return (c.text or "").strip() if c is not None and c.text else None

    parent = child(root, "parent")
    deps = []
    for section in ("dependencies",):
        d = child(root, section)
        if d is None:
            continue
        for dep in d:
            if _strip(dep.tag) != "dependency":
                continue
            deps.append({"groupId": txt(dep, "groupId"), "artifactId": txt(dep, "artifactId"),
                         "version": txt(dep, "version"), "scope": txt(dep, "scope")})
    # modules, including commented-out ones (they matter: code exists but is not built)
    modules = []
    mods = child(root, "modules")
    if mods is not None:
        modules = [(m.text or "").strip() for m in mods if _strip(m.tag) == "module"]
    commented = re.findall(r"<!--\s*<module>([^<]+)</module>\s*-->", text)
    props = {}
    pr = child(root, "properties")
    if pr is not None:
        props = {_strip(p.tag): (p.text or "").strip() for p in pr}
    plugins = re.findall(r"<artifactId>([\w.-]*plugin[\w.-]*)</artifactId>", text)
    return {
        "lang": "pom",
        "groupId": txt(root, "groupId") or txt(parent, "groupId"),
        "artifactId": txt(root, "artifactId"),
        "packaging": txt(root, "packaging") or "jar",
        "name": txt(root, "name"), "description": txt(root, "description"),
        "parent": {"groupId": txt(parent, "groupId"), "artifactId": txt(parent, "artifactId"),
                   "version": txt(parent, "version")} if parent is not None else None,
        "dependencies": deps, "modules": modules, "commented_modules": commented,
        "properties": props, "plugins": sorted(set(plugins)),
    }


def _flatten(prefix: str, value, out: dict):
    if isinstance(value, dict):
        for k, v in value.items():
            _flatten(f"{prefix}.{k}" if prefix else str(k), v, out)
    elif isinstance(value, list):
        out[prefix] = ",".join(str(v) for v in value)
    else:
        out[prefix] = "" if value is None else str(value)


def extract_config(source: bytes, filename: str) -> dict:
    text = source.decode("utf-8", "replace")
    props: dict[str, str] = {}
    if filename.endswith((".yml", ".yaml")):
        try:
            for doc in yaml.safe_load_all(text):
                if isinstance(doc, dict):
                    _flatten("", doc, props)
        except yaml.YAMLError as e:
            return {"lang": "config", "error": str(e), "props": {}}
    else:
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith(("#", "!")) or "=" not in line:
                continue
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()
    profile = None
    m = re.match(r"application-([\w-]+)\.", filename)
    if m:
        profile = m.group(1)
    return {"lang": "config", "profile": profile, "props": props, "urls": _urls(props)}


_PLACEHOLDER = re.compile(r"\$\{([^:}]+)(?::([^}]*))?\}")


def resolve_placeholders(value: str) -> str:
    """'${DB_URL:jdbc:h2:mem:x}' -> 'jdbc:h2:mem:x' (use the default)."""
    return _PLACEHOLDER.sub(lambda m: m.group(2) or "", value)


def _urls(props: dict[str, str]) -> list[dict]:
    out = []
    for k, v in props.items():
        val = resolve_placeholders(v)
        if val.startswith(("http://", "https://")):
            u = urlparse(val)
            out.append({"key": k, "url": val, "host": u.hostname, "port": u.port, "path": u.path.rstrip("/")})
    return out


_CREATE = re.compile(r"create\s+table\s+(?:if\s+not\s+exists\s+)?[`\"]?(\w+)[`\"]?", re.I)
_ALTER = re.compile(r"alter\s+table\s+[`\"]?(\w+)[`\"]?", re.I)


def extract_sql(source: bytes) -> dict:
    text = source.decode("utf-8", "replace")
    return {"lang": "sql", "creates": sorted({t.lower() for t in _CREATE.findall(text)}),
            "alters": sorted({t.lower() for t in _ALTER.findall(text)})}


def extract_workflow(source: bytes) -> dict:
    try:
        doc = yaml.safe_load(source.decode("utf-8", "replace")) or {}
    except yaml.YAMLError as e:
        return {"lang": "ci", "error": str(e)}
    on = doc.get("on", doc.get(True, {}))  # YAML 1.1 parses bare `on:` as True
    steps, java = [], []
    for job_name, job in (doc.get("jobs") or {}).items():
        for st in job.get("steps", []) or []:
            steps.append({"job": job_name, "name": st.get("name") or st.get("uses"), "run": st.get("run")})
            if "setup-java" in str(st.get("uses", "")) and (st.get("with") or {}).get("java-version"):
                java.append(str(st["with"]["java-version"]))
    runs = " ".join(s["run"] or "" for s in steps)
    return {"lang": "ci", "name": doc.get("name"), "triggers": on if isinstance(on, (dict, list)) else str(on),
            "steps": steps, "runs_tests": bool(re.search(r"\b(test|verify)\b", runs)), "java_versions": java}


def extract_readme(source: bytes) -> dict:
    """Pull markdown tables (e.g. module → TMF API → team) out of the README."""
    text = source.decode("utf-8", "replace")
    tables, cur = [], None
    for line in text.splitlines():
        if line.strip().startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if all(re.fullmatch(r":?-+:?", c) for c in cells if c):
                continue
            if cur is None:
                cur = {"header": cells, "rows": []}
                tables.append(cur)
            else:
                cur["rows"].append(dict(zip(cur["header"], cells)))
        else:
            cur = None
    title = next((l.lstrip("# ").strip() for l in text.splitlines() if l.startswith("# ")), None)
    return {"lang": "markdown", "title": title, "tables": tables, "loc": text.count("\n") + 1}
