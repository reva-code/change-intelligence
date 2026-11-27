"""Tools for the implementation phase: the scope-guarded `Tools` from agent_tools, served in-process to the SDK.
Only exists after a human approved the analysis (Tools() itself refuses otherwise)."""
from __future__ import annotations

from claude_agent_sdk import create_sdk_mcp_server, tool

from ..agent_tools import Tools
from .analysis_tools import ok

IMPL_TOOL_NAMES = ["read_file", "search_code", "search_graph", "apply_patch", "compile", "run_tests", "git_diff"]
REVIEW_TOOL_NAMES = ["read_file", "search_code", "git_diff", "read_artifact", "record_code_review"]


def build_impl_tools(t: Tools) -> list:
    @tool("read_file", "Read a file of the branch worktree (repository-relative path), with line numbers.",
          {"type": "object", "properties": {"path": {"type": "string"}, "start_line": {"type": "integer"},
           "max_lines": {"type": "integer"}}, "required": ["path"]})
    async def read_file(args):
        return ok(t.read_file(args["path"], int(args.get("start_line") or 1), int(args.get("max_lines") or 300)))

    @tool("search_code", "Regex search over the branch worktree (optionally one module).",
          {"type": "object", "properties": {"pattern": {"type": "string"}, "module": {"type": "string"},
           "max_results": {"type": "integer"}}, "required": ["pattern"]})
    async def search_code(args):
        return ok(t.search_code(args["pattern"], args.get("module"), int(args.get("max_results") or 40)))

    @tool("search_graph", "Search the code graph for classes, methods, endpoints by name.",
          {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["query"]})
    async def search_graph(args):
        return ok(t.search_graph(args["query"], int(args.get("limit") or 15)))

    @tool("apply_patch", "Replace exactly one occurrence of old_text with new_text in path; old_text \"\" creates a new "
          "file. Every change is checked against the approved plan by the scope guard.",
          {"type": "object", "properties": {"path": {"type": "string"}, "old_text": {"type": "string"},
           "new_text": {"type": "string"}}, "required": ["path", "old_text", "new_text"]})
    async def apply_patch(args):
        return ok(t.apply_patch(args["path"], args["old_text"], args["new_text"]))

    @tool("compile", "Compile the service being changed (main and test sources) with the CI's JDK.", {})
    async def compile_(args):
        return ok(t.compile())

    @tool("run_tests", "Run test classes (simple names) of the service being changed and compare with the baseline: "
          "only regressions, failing new tests and changed failures are yours.",
          {"type": "object", "properties": {"test_classes": {"type": "array", "items": {"type": "string"}}},
           "required": ["test_classes"]})
    async def run_tests(args):
        return ok(t.run_tests(list(args.get("test_classes") or [])))

    @tool("git_diff", "Your changes so far (diff against the analysed commit).", {})
    async def git_diff(args):
        return ok(t.git_diff())

    return [read_file, search_code, search_graph, apply_patch, compile_, run_tests, git_diff]


def impl_server(t: Tools):
    tools = build_impl_tools(t)
    return create_sdk_mcp_server("ci", tools=tools), tools


def build_review_tools(t: Tools, run: dict, on_verdict) -> list:
    """Read-only tools for the Code Reviewer plus record_code_review (no apply_patch, compile or run_tests)."""
    impl = {x.name: x for x in build_impl_tools(t)}

    @tool("read_artifact", "Read a hand-off document: functional-spec (the acceptance contract), technical-design or "
          "test-strategy.", {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]})
    async def read_artifact(args):
        art = (run.get("artifacts") or {}).get(args["name"])
        return ok(art["content"] if art else f"no document {args['name']}")

    @tool("record_code_review", "Record your verdict on the Coder's real diff: APPROVED, or REJECTED with specific "
          "issues (contract id, file, what is wrong). Call once.",
          {"type": "object", "properties": {
              "verdict": {"type": "string", "enum": ["APPROVED", "REJECTED"]},
              "issues": {"type": "array", "maxItems": 10, "items": {"type": "object", "properties": {
                  "contract_id": {"type": "string"}, "file": {"type": "string"}, "issue": {"type": "string", "maxLength": 400}},
                  "required": ["issue"]}}},
           "required": ["verdict", "issues"]})
    async def record_code_review(args):
        on_verdict(args)
        return ok("recorded")

    return [impl["read_file"], impl["search_code"], impl["git_diff"], read_artifact, record_code_review]


def review_server(t: Tools, run: dict, on_verdict):
    tools = build_review_tools(t, run, on_verdict)
    return create_sdk_mcp_server("ci", tools=tools), tools
