"""BMAD-style hand-off documents.

Each role records structured data through a tool; the document is rendered from that data (deterministic, no extra
model output) and saved with the run. Reviews are attached to the document they judge:
  validation.md, functional-spec.md, technical-design.md, test-strategy.md   (analysis)
  code-review.md, test-report.md                                              (build)
"""
from __future__ import annotations

import time
from pathlib import Path

ORDER = ["ticket", "validation", "functional-spec", "technical-design", "test-strategy", "code-review", "test-report"]
TITLES = {"ticket": "Work item (as received from Azure DevOps)", "validation": "Validation", "functional-spec": "Functional specification",
          "technical-design": "Technical design", "test-strategy": "Test strategy",
          "code-review": "Code review", "test-report": "Test report"}
MAX_REVIEW_ROUNDS = 2


def _short(nid: str) -> str:
    if nid.startswith("new:"):
        return "+" + nid[4:]
    return nid.split("#")[-1] if "#" in nid else nid.split("/")[-1].split(".")[-1].split(":")[-1]


def render(name: str, run: dict) -> str:
    t = run.get("ticket") or {}
    head = f"# {TITLES[name]}\n\nWork item #{run['ticket_id']}: {t.get('title', '')}\n\n"
    if name == "ticket":
        lines = [f"# Work item #{run['ticket_id']}: {t.get('title', '')}", "",
                 f"- **Type:** {t.get('type') or '-'}", f"- **State:** {t.get('state') or '-'}",
                 f"- **Priority:** {t.get('priority') or '-'}", f"- **Tags:** {', '.join(t.get('tags') or []) or '-'}",
                 f"- **Link:** {t.get('url') or '-'}", f"- **Fetched for run:** {run['id']}", "",
                 "## Description", "", t.get("description") or "-", "",
                 "## Acceptance criteria", "", t.get("acceptance_criteria") or "-", ""]
        if t.get("related_ids"):
            lines += ["## Related work items", "", ", ".join(f"#{i}" for i in t["related_ids"]), ""]
        if t.get("comments"):
            lines += ["## Comments", ""] + [f"- **{c.get('author')}** ({(c.get('date') or '')[:10]}): {c.get('text')}"
                                            for c in t["comments"]] + [""]
        return "\n".join(lines)
    if name == "validation":
        v = run.get("validation") or {}
        out = head + f"**Verdict:** {v.get('verdict', '?')}\n\n"
        if v.get("questions"):
            out += "## Questions for the requester\n" + "\n".join(
                f"- **{q['id']}** ({'blocking' if q.get('blocking') else 'non-blocking'}): {q['question']}"
                + (f"\n  - Answer ({a['by']}): {a['answer']}" if (a := (run.get('clarifications') or {}).get(q['id'])) else "")
                for q in v["questions"]) + "\n\n"
        cl = run.get("clarifications") or {}
        shown = {q["id"] for q in v.get("questions", [])}
        extra = {k: c for k, c in cl.items() if k not in shown}
        if extra:
            out += "## Answered questions\n" + "\n".join(
                f"- **{k}**: {c.get('question', '')}\n  - Answer ({c['by']}): {c['answer']}" for k, c in extra.items()) + "\n\n"
        if v.get("assumptions"):
            out += "## Assumptions\n" + "\n".join(f"- {a}" for a in v["assumptions"]) + "\n"
        return out
    if name == "functional-spec":
        r = run.get("requirements") or {}
        out = head + f"{r.get('summary', '')}\n\n## Acceptance contract\n" + "\n".join(
            f"- **{x['id']}** ({x['kind']}): {x['text']}" for x in r.get("requirements", [])) + "\n\n"
        if r.get("domain_mapping"):
            out += "## Business term → code\n" + "\n".join(
                f"- {m['ticket_term']} → `{m['code_term']}` ({m['rationale']})" for m in r["domain_mapping"]) + "\n\n"
        for k, title in (("assumptions", "Assumptions"), ("open_questions", "Open questions")):
            if r.get(k):
                out += f"## {title}\n" + "\n".join(f"- {x}" for x in r[k]) + "\n\n"
        return out
    if name == "technical-design":
        s, p, i = run.get("scope") or {}, run.get("plan") or {}, run.get("impact") or {}
        c = i.get("counts", {})
        out = head + f"{p.get('approach', '')}\n\n## What changes\n" + "\n".join(
            f"- `{_short(x['node_id'])}` ({x['change']}): {x['reason']}" for x in s.get("seeds", [])) + "\n"
        if s.get("additions"):
            out += "\n## New elements\n" + "\n".join(f"- {a['kind']} `{a.get('signature') or a['name']}`" for a in s["additions"]) + "\n"
        if c:
            out += (f"\n## Impact\n{c.get('components')} components ({c.get('high')} high, {c.get('medium')} medium), "
                    f"{c.get('services')} service(s), {c.get('endpoints')} endpoints, {c.get('missing_tests')} missing tests\n")
        out += "\n## Plan\n" + "\n".join(
            f"{st['n']}. **{st['title']}** ({', '.join(st['requirement_ids'])}): {st['description']}"
            + ("\n   Files: " + ", ".join(f"`{f.split('/')[-1]}`" for f in st["files"] + st["new_files"]) if st["files"] + st["new_files"] else "")
            for st in p.get("steps", [])) + "\n"
        if p.get("risks"):
            out += "\n## Risks\n" + "\n".join(f"- [{r['severity']}] {r['risk']} (mitigation: {r['mitigation']})" for r in p["risks"]) + "\n"
        if p.get("questions_for_reviewer"):
            out += "\n## Decisions for the approver\n" + "\n".join(f"- {q}" for q in p["questions_for_reviewer"]) + "\n"
        return out
    if name == "test-strategy":
        tp = run.get("test_plan") or {}
        out = head + f"{tp.get('strategy', '')}\n\n"
        for level in ("unit", "integration", "api", "regression"):
            cases = [x for x in tp.get("cases", []) if x["level"] == level]
            if cases:
                out += f"## {level.title()} tests\n" + "\n".join(
                    f"- **{x['title']}** ({', '.join(x['requirement_ids'])}) in `{_short(x['test_class'])}`: "
                    f"given {x['given']}, when {x['when']}, then {x['then']}" for x in cases) + "\n\n"
        if tp.get("not_covered"):
            out += "## Not covered\n" + "\n".join(f"- {n['what']}: {n['why']}" for n in tp["not_covered"]) + "\n"
        return out
    if name == "code-review":
        rv = run.get("implementation", {}).get("code_reviews") or []
        out = head
        for r in rv:
            out += f"## Round {r['round']}: {r['verdict']}\n" + "\n".join(
                f"- {x.get('contract_id') or ''} `{(x.get('file') or '').split('/')[-1]}`: {x['issue']}" for x in r.get("issues", [])) + "\n\n"
        return out
    if name == "test-report":
        im = run.get("implementation") or {}
        out = head
        for r in im.get("test_rounds", []):
            k = r.get("counts") or {}
            out += (f"- **{r['label']}**: " + ("compile failed" if not r.get("compile") else
                    f"{k.get('passed', 0) + k.get('fixed', 0)} passed, {r.get('blocking', 0)} new failures, "
                    f"{k.get('preexisting', 0)} pre-existing, {k.get('inherited', 0)} inherited") + "\n")
        return out
    raise KeyError(name)


def save(run: dict, name: str, data_dir: Path | None = None, status: str | None = None) -> dict:
    art = run.setdefault("artifacts", {}).setdefault(name, {"name": name, "title": TITLES[name], "reviews": []})
    art["content"] = render(name, run)
    art["updated_at"] = time.time()
    if status:
        art["status"] = status
    else:
        art.setdefault("status", "draft")
    if data_dir is not None:
        d = data_dir / "runs" / run["id"]
        d.mkdir(parents=True, exist_ok=True)
        fname = f"ticket-{run['ticket_id']}.md" if name == "ticket" else f"{name}.md"
        art["file"] = str(d / fname)
        (d / fname).write_text(art["content"] + _reviews_md(art))
    return art


def _reviews_md(art: dict) -> str:
    if not art.get("reviews"):
        return ""
    return "\n---\n## Reviews\n" + "\n".join(
        f"- Round {r['round']}: **{r['verdict']}**" + "".join(f"\n  - {i}" for i in r.get("issues", []))
        for r in art["reviews"]) + "\n"
