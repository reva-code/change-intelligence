# Skills

One folder per skill, each with a `SKILL.md`: the playbook an agent loads when it does that job. Edit the text and the
next run follows it.

| Skill | Used by |
|---|---|
| `bmad-workflow` | orchestrator (team lead) |
| `validate-ticket` | validator |
| `write-functional-spec` | analyst |
| `design-change` | architect |
| `write-test-strategy` | qa |
| `review-document` | reviewer |
| `implement-approved-plan`, `repair-test-failures` | coder |
| `review-code` | code-reviewer |
| `explore-code-graph` | validator, analyst, architect |

Which agent may load which skill is set in `agents/*.md`. `.claude/skills` is a link to this folder because that is
where Claude Code and the Agent SDK look for project skills.
