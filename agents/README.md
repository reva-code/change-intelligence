# Agents

One file per agent. The YAML header is the agent's settings; the text below it is its instructions.

| field | meaning |
|---|---|
| `name` | must match the file name |
| `kind` | `main` (runs a session: orchestrator, coder, code-reviewer) or `subagent` (works for the orchestrator) |
| `description` | when the orchestrator should use it (subagents) |
| `model` | `haiku`, `sonnet` or `opus` |
| `tools` | the ci tools it may use (see changeintel/agentic/*_tools.py); `Skill` is added automatically |
| `skills` | playbooks from `.claude/skills/` it may load |
| `max_turns` | turn limit |

Edit a file and the next run uses it; no code changes. The files are checked when loaded: unknown tools, unknown
skills or an unknown model stop the run with a clear error. Budgets and safety rules (hooks, scope guard, approval
gates) stay in code on purpose: an instruction file cannot loosen them.

These live here, not in `.claude/agents/`, because Claude Code loads `.claude/agents/` into every session automatically;
the service decides which agent runs where.
