"""Generate the Grafana dashboards (grafana/dashboards/*.json). Run after editing: python observability/build_dashboards.py

Data sources (provisioned in grafana/provisioning/datasources/datasources.yml):
  litellm-db  LiteLLM's Postgres, read-only login (cost and timing columns only)
  ci-engine   the engine's /reporting/* JSON endpoints (Infinity)
  prometheus  engine /metrics and blackbox probes of every service
  loki        logs of the engine, LiteLLM, Backstage, the relay and the Docker services (collected by Alloy)
"""
from __future__ import annotations

import json
from pathlib import Path

OUT = Path(__file__).parent / "grafana" / "dashboards"
PG = {"type": "grafana-postgresql-datasource", "uid": "litellm-db"}
ENGINE = {"type": "yesoreyeram-infinity-datasource", "uid": "ci-engine"}
PROM = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}


# ── panel helpers ────────────────────────────────────────────────
class Grid:
    """Places panels left to right, 24 columns wide."""

    def __init__(self):
        self.x = self.y = self.row_h = 0
        self.next_id = 1

    def place(self, panel: dict, w: int, h: int) -> dict:
        if self.x + w > 24:
            self.x, self.y, self.row_h = 0, self.y + self.row_h, 0
        panel["gridPos"] = {"x": self.x, "y": self.y, "w": w, "h": h}
        panel["id"] = self.next_id
        self.next_id += 1
        self.x += w
        self.row_h = max(self.row_h, h)
        return panel

    def row(self, title: str) -> dict:
        if self.x:
            self.x, self.y, self.row_h = 0, self.y + self.row_h, 0
        p = {"type": "row", "title": title, "collapsed": False, "panels": [],
             "gridPos": {"x": 0, "y": self.y, "w": 24, "h": 1}, "id": self.next_id}
        self.next_id += 1
        self.y += 1
        return p


def sql(ref: str, query: str, fmt: str = "table") -> dict:
    return {"refId": ref, "datasource": PG, "rawQuery": True, "editorMode": "code", "format": fmt, "rawSql": query}


def engine(ref: str, path: str, columns: list[tuple[str, str, str]] | None = None) -> dict:
    t = {"refId": ref, "datasource": ENGINE, "type": "json", "source": "url", "parser": "backend", "format": "table",
         "url": path, "url_options": {"method": "GET"}, "root_selector": ""}
    if columns:
        t["columns"] = [{"selector": s, "text": text, "type": typ} for s, text, typ in columns]
    return t


def prom(ref: str, expr: str, legend: str = "", instant: bool = False) -> dict:
    return {"refId": ref, "datasource": PROM, "expr": expr, "legendFormat": legend, "range": not instant,
            "instant": instant}


def logql(ref: str, expr: str, legend: str = "") -> dict:
    return {"refId": ref, "datasource": LOKI, "expr": expr, "legendFormat": legend, "queryType": "range",
            "editorMode": "code"}


def keep_column_order(panel: dict) -> dict:
    """The engine data source returns columns alphabetically; put them back in the order they were listed."""
    cols = [c["text"] for t in panel.get("targets", []) for c in t.get("columns", [])]
    if cols:
        panel.setdefault("transformations", []).append(
            {"id": "organize", "options": {"indexByName": {c: i for i, c in enumerate(cols)}}})
    return panel


def stat(title, targets, unit="none", decimals=None, thresholds=None, mappings=None, desc="", text_mode="value",
         color_mode="value", fields=""):
    defaults = {"unit": unit, "color": {"mode": "thresholds"},
                "thresholds": {"mode": "absolute", "steps": thresholds or [{"color": "text", "value": None}]}}
    if decimals is not None:
        defaults["decimals"] = decimals
    if mappings:
        defaults["mappings"] = mappings
    return {"type": "stat", "title": title, "description": desc, "targets": targets,
            "fieldConfig": {"defaults": defaults, "overrides": []},
            "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": fields, "values": False},
                        "textMode": text_mode, "colorMode": color_mode, "graphMode": "none", "justifyMode": "auto",
                        "orientation": "auto", "wideLayout": True}}


def table(title, targets, overrides=None, desc="", transformations=None, sort=None, unit="none"):
    p = {"type": "table", "title": title, "description": desc, "targets": targets, "transformations": list(transformations or []),
         "fieldConfig": {"defaults": {"unit": unit, "custom": {"align": "auto", "filterable": True,
                                                               "cellOptions": {"type": "auto"}}},
                         "overrides": overrides or []},
         "options": {"showHeader": True, "cellHeight": "sm", "footer": {"show": False}}}
    keep_column_order(p)
    if sort:
        p["options"]["sortBy"] = [{"displayName": sort[0], "desc": sort[1]}]
    return p


def barchart(title, targets, x, unit="none", desc="", stacking="none", transformations=None, horizontal=False,
             overrides=None):
    p = {"type": "barchart", "title": title, "description": desc, "targets": targets,
         "fieldConfig": {"defaults": {"unit": unit, "color": {"mode": "palette-classic"},
                                      "custom": {"fillOpacity": 85, "lineWidth": 0}},
                         "overrides": overrides or []},
         "options": {"xField": x, "orientation": "horizontal" if horizontal else "auto", "stacking": stacking,
                     "showValue": "auto", "barWidth": 0.7, "groupWidth": 0.75,
                     "xTickLabelRotation": 0 if horizontal else -45, "xTickLabelMaxLength": 14,
                     "legend": {"showLegend": True, "displayMode": "list", "placement": "bottom"},
                     "tooltip": {"mode": "multi"}}}
    if transformations:
        p["transformations"] = transformations
    return keep_column_order(p)


def timeseries(title, targets, unit="none", desc="", bars=False, stacking="none", legend="list"):
    custom = {"drawStyle": "bars" if bars else "line", "fillOpacity": 70 if bars else 12, "lineWidth": 1 if bars else 2,
              "showPoints": "never", "stacking": {"mode": stacking}, "barAlignment": 0}
    return {"type": "timeseries", "title": title, "description": desc, "targets": targets,
            "fieldConfig": {"defaults": {"unit": unit, "color": {"mode": "palette-classic"}, "custom": custom},
                            "overrides": []},
            "options": {"legend": {"showLegend": True, "displayMode": legend, "placement": "bottom",
                                   "calcs": ["sum"] if legend == "table" else []},
                        "tooltip": {"mode": "multi", "sort": "desc"}}}


def piechart(title, targets, transformations=None, desc="", colors: dict[str, str] | None = None):
    overrides = [{"matcher": {"id": "byName", "options": name},
                  "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": c}}]}
                 for name, c in (colors or {}).items()]
    p = {"type": "piechart", "title": title, "description": desc, "targets": targets,
         "fieldConfig": {"defaults": {"color": {"mode": "palette-classic"}}, "overrides": overrides},
         "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                     "pieType": "donut", "displayLabels": ["name", "value"],
                     "legend": {"showLegend": True, "displayMode": "table", "placement": "right",
                                "values": ["value", "percent"]}}}
    if transformations:
        p["transformations"] = transformations
    return p


def link_override(field: str, url: str, title: str) -> dict:
    return {"matcher": {"id": "byName", "options": field},
            "properties": [{"id": "links", "value": [{"title": title, "url": url, "targetBlank": True}]}]}


def prop(field: str, **props) -> dict:
    return {"matcher": {"id": "byName", "options": field},
            "properties": [{"id": k.replace("__", "."), "value": v} for k, v in props.items()]}


def organize(rename: dict[str, str], exclude: list[str] = (), order: list[str] | None = None) -> dict:
    opts = {"renameByName": rename, "excludeByName": {k: True for k in exclude}}
    if order:
        opts["indexByName"] = {k: i for i, k in enumerate(order)}
    return {"id": "organize", "options": opts}


GREEN, AMBER, RED = "green", "orange", "red"


def dashboard(uid, title, description, panels, templating=None, time_from="now-30d", refresh="1m"):
    return {"uid": uid, "title": title, "description": description, "tags": ["change-intelligence"],
            "timezone": "browser", "schemaVersion": 41, "version": 1, "editable": False, "graphTooltip": 1,
            "time": {"from": time_from, "to": "now"}, "refresh": refresh,
            "links": [{"type": "dashboards", "tags": ["change-intelligence"], "asDropdown": False,
                       "includeVars": False, "keepTime": True, "title": "Change Intelligence"}],
            "templating": {"list": templating or []}, "annotations": {"list": []}, "panels": panels}


# ── 1. LLM spend & budgets (LiteLLM's database) ─────────────────
CI_TEAM = "(SELECT team_id FROM \"LiteLLM_TeamTable\" WHERE team_alias = 'change-intelligence')"
FROM = "\"LiteLLM_SpendLogs\" s LEFT JOIN \"LiteLLM_VerificationToken\" k ON k.token = s.api_key"
WHERE = ("$__timeFilter(s.\"startTime\")"
         " AND (${scope:sqlstring} = 'all' OR s.team_id IN " + CI_TEAM + ")"
         " AND (${run:sqlstring} = '' OR k.key_alias LIKE '%' || ${run:sqlstring} || '%')")
AGENT = ("CASE WHEN s.model_group LIKE 'ci-%' THEN substr(s.model_group, 4) "
         "ELSE coalesce(nullif(s.model_group, ''), s.model, '(unknown)') END")


def llm_spend() -> dict:
    g = Grid()
    usd = "currencyUSD"
    panels = [
        g.place(stat("Spend", [sql("A", f"SELECT coalesce(sum(s.spend), 0) AS \"Spend\" FROM {FROM} WHERE {WHERE}")],
                     unit=usd, decimals=2, desc="What LiteLLM charged for model calls in the time range."), 4, 4),
        g.place(stat("Model calls", [sql("A", f"SELECT count(*) AS \"Calls\" FROM {FROM} WHERE {WHERE}")]), 4, 4),
        g.place(stat("Tokens", [sql("A", f"SELECT coalesce(sum(s.total_tokens), 0) AS \"Tokens\" FROM {FROM} WHERE {WHERE}")],
                     unit="short"), 4, 4),
        g.place(stat("Failed calls", [sql("A", f"SELECT coalesce(avg(CASE WHEN s.status = 'success' THEN 0 ELSE 1 END), 0) "
                                               f"AS \"Failed\" FROM {FROM} WHERE {WHERE}")],
                     unit="percentunit", decimals=1,
                     thresholds=[{"color": GREEN, "value": None}, {"color": AMBER, "value": 0.05},
                                 {"color": RED, "value": 0.2}],
                     desc="Share of calls LiteLLM did not complete (budget refusals, upstream errors)."), 4, 4),
        g.place(stat("Avg call time", [sql("A", f"SELECT avg(s.request_duration_ms) / 1000.0 AS \"Seconds\" FROM {FROM} WHERE {WHERE}")],
                     unit="s", decimals=1), 4, 4),
        g.place(stat("Runs with a key", [sql("A", f"SELECT count(DISTINCT k.key_alias) AS \"Runs\" FROM {FROM} WHERE {WHERE} "
                                                  "AND k.key_alias LIKE 'ticket-%'")],
                     desc="Ticket runs that made model calls in the time range (one LiteLLM key per run)."), 4, 4),
        g.place(timeseries("Spend per day, by agent",
                           [sql("A", f"SELECT $__timeGroupAlias(s.\"startTime\", '1d'), {AGENT} AS metric, "
                                     f"sum(s.spend) AS value FROM {FROM} WHERE {WHERE} GROUP BY 1, 2 ORDER BY 1",
                                fmt="time_series")],
                           unit=usd, bars=True, stacking="normal", legend="table"), 16, 9),
        g.place(barchart("Spend by agent",
                         [sql("A", f"SELECT {AGENT} AS \"Agent\", sum(s.spend) AS \"Spend\" FROM {FROM} WHERE {WHERE} "
                                   "GROUP BY 1 ORDER BY 2 DESC")],
                         x="Agent", unit=usd, horizontal=True,
                         desc="The agent is the LiteLLM model name (ci-coder → coder). Change its model in "
                              "LiteLLM → Models."), 8, 9),
        g.place(barchart("Spend by real model",
                         [sql("A", f"SELECT s.model AS \"Model\", sum(s.spend) AS \"Spend\", count(*) AS \"Calls\" "
                                   f"FROM {FROM} WHERE {WHERE} GROUP BY 1 ORDER BY 2 DESC")],
                         x="Model", unit=usd, horizontal=True,
                         overrides=[prop("Calls", unit="none", custom__hideFrom={"viz": True, "legend": True,
                                                                                    "tooltip": False})]), 8, 8),
        g.place(timeseries("Tokens per day",
                           [sql("A", f"SELECT $__timeGroupAlias(s.\"startTime\", '1d'), sum(s.prompt_tokens) AS \"Input\", "
                                     f"sum(s.completion_tokens) AS \"Output\" FROM {FROM} WHERE {WHERE} GROUP BY 1 ORDER BY 1",
                                fmt="time_series")],
                           unit="short", bars=True, stacking="normal"), 16, 8),
        g.row("Budgets per ticket run"),
        g.place(table("Budget used per run",
                      [sql("A", "SELECT k.key_alias AS \"Run key\", k.created_at AS \"Created\", "
                                "round(k.spend::numeric, 4) AS \"Spent\", coalesce(k.max_budget, b.max_budget) AS \"Limit\", "
                                "CASE WHEN coalesce(k.max_budget, b.max_budget) > 0 "
                                "THEN k.spend / coalesce(k.max_budget, b.max_budget) END AS \"Used\", "
                                "greatest(coalesce(k.max_budget, b.max_budget) - k.spend, 0) AS \"Left\", "
                                "CASE WHEN k.blocked THEN 'closed' ELSE 'open' END AS \"Key\" "
                                "FROM \"LiteLLM_VerificationToken\" k "
                                "LEFT JOIN \"LiteLLM_BudgetTable\" b ON b.budget_id = k.budget_id "
                                f"WHERE k.team_id IN {CI_TEAM} AND $__timeFilter(k.created_at) "
                                "AND (${run:sqlstring} = '' OR k.key_alias LIKE '%' || ${run:sqlstring} || '%') "
                                "ORDER BY k.created_at DESC")],
                      desc="Each run has its own LiteLLM key; its limit comes from the ci-ticket-run budget unless "
                           "raised on the key. Raise a limit in LiteLLM → Virtual Keys. A key is closed when the run "
                           "is rejected or its PR is created.",
                      overrides=[prop("Spent", unit="currencyUSD", decimals=2),
                                 prop("Limit", unit="currencyUSD", decimals=2),
                                 prop("Left", unit="currencyUSD", decimals=2),
                                 prop("Used", unit="percentunit", decimals=0, max=1, min=0,
                                      custom__cellOptions={"type": "gauge", "mode": "basic"},
                                      color={"mode": "thresholds"},
                                      thresholds={"mode": "absolute", "steps": [
                                          {"color": GREEN, "value": None}, {"color": AMBER, "value": 0.75},
                                          {"color": RED, "value": 0.95}]}),
                                 prop("Key", mappings=[{"type": "value", "options": {
                                     "open": {"color": "blue", "index": 0},
                                     "closed": {"color": "text", "index": 1}}}],
                                      custom__cellOptions={"type": "color-text"})]), 24, 9),
        g.place(barchart("Spend per run (time range)",
                         [sql("A", f"SELECT replace(k.key_alias, 'ticket-', '#') AS \"Run\", sum(s.spend) AS \"Spend\" "
                                   f"FROM {FROM} WHERE {WHERE} AND k.key_alias LIKE 'ticket-%' "
                                   "GROUP BY 1 ORDER BY 2 DESC LIMIT 20")],
                         x="Run", unit="currencyUSD", horizontal=True), 12, 9),
        g.place(table("Failed model calls",
                      [sql("A", f"SELECT s.\"startTime\" AS \"Time\", {AGENT} AS \"Agent\", s.model AS \"Model\", "
                                "coalesce(k.key_alias, '(no key)') AS \"Run key\", s.status AS \"Status\", "
                                "s.request_duration_ms / 1000.0 AS \"Seconds\" "
                                f"FROM {FROM} WHERE {WHERE} AND s.status <> 'success' "
                                "ORDER BY s.\"startTime\" DESC LIMIT 200")],
                      desc="Budget refusals show up here too. Details are in LiteLLM → Logs.",
                      overrides=[prop("Seconds", unit="s", decimals=1)]), 12, 9),
    ]
    templating = [
        {"type": "custom", "name": "scope", "label": "Apps", "query": "Change Intelligence : ci,All LiteLLM apps : all",
         "current": {"text": "Change Intelligence", "value": "ci"}, "options": [], "hide": 0},
        {"type": "textbox", "name": "run", "label": "Run id (optional)", "query": "",
         "current": {"text": "", "value": ""}, "hide": 0},
    ]
    return dashboard("ci-llm-spend", "Change Intelligence · LLM spend & budgets",
                     "Model spend, tokens and per-run budgets, from LiteLLM's own records.", panels, templating)


# ── 2. Pipeline health (engine) ─────────────────────────────────
RUN_COLUMNS = [("run_id", "Run", "string"), ("ticket", "Ticket", "string"), ("title", "Title", "string"),
               ("state", "State", "string"), ("stage", "Stage", "string"), ("created", "Started", "timestamp"),
               ("hours_open", "Hours open", "number"), ("risk_level", "Risk", "string"),
               ("analysis_review_rounds", "Review rounds", "number"), ("analysis_decision", "Analysis", "string"),
               ("engine_cost_usd", "Engine cost", "number"), ("pr_number", "PR", "number"), ("pr_url", "pr_url", "string")]

STATE_COLORS = {"pr_created": "green", "awaiting_approval": "blue", "failed": "red", "paused_limit": "orange",
                "rejected": "purple", "implementing": "yellow", "analyzing": "yellow", "needs_review": "orange",
                "ready_for_pr": "light-green", "approved": "light-blue", "publishing": "yellow"}


def state_mappings() -> list:
    return [{"type": "value", "options": {k: {"color": v, "index": i} for i, (k, v) in enumerate(STATE_COLORS.items())}}]


def pipeline() -> dict:
    g = Grid()
    s = lambda title, field, **kw: g.place(stat(title, [engine("A", "/reporting/summary")], fields=f"/^{field}$/",
                                                text_mode="value", **kw), 3, 4)
    panels = [
        s("Runs", "runs"),
        s("In progress", "in_progress", thresholds=[{"color": "yellow", "value": None}]),
        s("Awaiting approval", "awaiting_approval", thresholds=[{"color": "blue", "value": None}],),
        s("PRs created", "prs_created", thresholds=[{"color": GREEN, "value": None}]),
        s("Failed", "failed", thresholds=[{"color": "text", "value": None}, {"color": RED, "value": 1}]),
        s("Paused (limit)", "paused", thresholds=[{"color": "text", "value": None}, {"color": AMBER, "value": 1}]),
        s("Analysis approval rate", "approval_rate", unit="percentunit", decimals=0),
        s("Median hours to PR", "median_hours_to_pr", unit="h", decimals=1),
        g.place(piechart("Runs by state", [engine("A", "/reporting/runs", [("run_id", "run_id", "string"),
                                                                            ("state", "state", "string")])],
                         transformations=[{"id": "groupBy", "options": {"fields": {
                             "state": {"aggregations": [], "operation": "groupby"},
                             "run_id": {"aggregations": ["count"], "operation": "aggregate"}}}},
                                          # one field per state, so each slice can have its state's colour
                                          {"id": "rowsToFields", "options": {"mappings": [
                                              {"fieldName": "state", "handlerKey": "field.name"},
                                              {"fieldName": "run_id (count)", "handlerKey": "field.value"}]}}], desc="Runs per current state.", colors=STATE_COLORS), 8, 10),
        g.place(barchart("Time per stage",
                         [engine("A", "/reporting/stage-summary",
                                 [("stage", "Stage", "string"), ("median_seconds", "Median", "number"),
                                  ("avg_seconds", "Average", "number")])],
                         x="Stage", unit="s", horizontal=True,
                         desc="How long each pipeline stage takes across runs. Analysis stages include waiting for "
                              "the model; 'approval' is the time a human took to decide. Longest times are in the engine's "
                              "/reporting/stage-summary."), 16, 10),
        g.row("Runs"),
        g.place(table("All runs", [engine("A", "/reporting/runs", RUN_COLUMNS)],
                      sort=("Started", True),
                      overrides=[prop("State", mappings=state_mappings(), custom__cellOptions={"type": "color-text"}),
                                 prop("Engine cost", unit="currencyUSD", decimals=2),
                                 prop("Hours open", decimals=1),
                                 prop("Risk", mappings=[{"type": "value", "options": {
                                     "LOW": {"color": GREEN, "index": 0}, "MEDIUM": {"color": AMBER, "index": 1},
                                     "HIGH": {"color": RED, "index": 2}}}], custom__cellOptions={"type": "color-text"}),
                                 link_override("PR", "${__data.fields.pr_url}", "Open pull request"),
                                 prop("pr_url", custom__hidden=True)],
                      desc="Engine cost is the engine's own figure per run. LiteLLM's (authoritative) spend is on the "
                           "LLM spend dashboard."), 24, 11),
        g.place(table("Approval decisions", [engine("A", "/reporting/approvals",
                                                    [("at", "When", "timestamp"), ("ticket", "Ticket", "string"),
                                                     ("run_id", "Run", "string"), ("gate", "Gate", "string"),
                                                     ("decision", "Decision", "string"), ("actor", "By", "string"),
                                                     ("comment", "Comment", "string")])],
                      sort=("When", True),
                      overrides=[prop("Decision", mappings=[{"type": "value", "options": {
                          "approved": {"color": GREEN, "index": 0}, "rejected": {"color": RED, "index": 1}}}],
                                      custom__cellOptions={"type": "color-text"})]), 24, 8),
    ]
    return dashboard("ci-pipeline", "Change Intelligence · Pipeline health",
                     "Ticket runs from analysis to pull request: states, stage times, approvals.", panels)


# ── 3. Code quality & tests (engine) ────────────────────────────
QUALITY_COLUMNS = [("ticket", "Ticket", "string"), ("run_id", "Run", "string"), ("title", "Title", "string"),
                   ("state", "State", "string"),
                   ("baseline_passed", "Before: passing", "number"), ("baseline_total", "Before: total", "number"),
                   ("final_passed", "After: passing", "number"), ("final_total", "After: total", "number"),
                   ("new_failures", "New failures", "number"), ("regressions", "Regressions", "number"),
                   ("preexisting_failures", "Already failing", "number"), ("tests_added", "Tests added", "number"),
                   ("code_review_rounds", "Code review rounds", "number"),
                   ("code_review_final", "Code review", "string"), ("repairs", "Repairs", "number"),
                   ("planned_files", "Files planned", "number"), ("actual_files", "Files changed", "number"),
                   ("planned_not_done", "Planned, not done", "number"), ("unplanned_files", "Unplanned files", "number"),
                   ("deferred_steps", "Deferred steps", "number"), ("scope_flags", "Scope flags", "number"),
                   ("risk_score", "Risk", "number"), ("pr_number", "PR", "number"), ("pr_url", "pr_url", "string")]


def quality() -> dict:
    g = Grid()
    s = lambda title, field, w=4, **kw: g.place(stat(title, [engine("A", "/reporting/summary")], fields=f"/^{field}$/",
                                                     text_mode="value", **kw), w, 4)
    zero_good = [{"color": GREEN, "value": None}, {"color": RED, "value": 1}]
    panels = [
        s("Implemented runs", "implemented"),
        s("Verified (no new failures)", "verified", thresholds=[{"color": GREEN, "value": None}]),
        s("New test failures", "new_failures", thresholds=zero_good,
          desc="Failures the change introduced, after repairs. Failures that existed before are not counted."),
        s("Regressions", "regressions", thresholds=zero_good),
        s("Tests added", "tests_added"),
        s("Avg code review rounds", "avg_code_review_rounds", decimals=1,
          thresholds=[{"color": GREEN, "value": None}, {"color": AMBER, "value": 1.5}, {"color": RED, "value": 2}]),
        g.row("Per implemented run"),
        g.place(table("Tests, reviews and plan vs actual",
                      [engine("A", "/reporting/runs?implemented=true", QUALITY_COLUMNS)],
                      transformations=None,
                      sort=("Ticket", True),
                      overrides=[prop("New failures", custom__cellOptions={"type": "color-background", "mode": "basic"},
                                      color={"mode": "thresholds"},
                                      thresholds={"mode": "absolute", "steps": zero_good}),
                                 prop("Regressions", custom__cellOptions={"type": "color-background", "mode": "basic"},
                                      color={"mode": "thresholds"},
                                      thresholds={"mode": "absolute", "steps": zero_good}),
                                 prop("Code review", mappings=[{"type": "value", "options": {
                                     "APPROVED": {"color": GREEN, "index": 0}, "REJECTED": {"color": AMBER, "index": 1}}}],
                                      custom__cellOptions={"type": "color-text"}),
                                 link_override("PR", "${__data.fields.pr_url}", "Open pull request"),
                                 prop("pr_url", custom__hidden=True)],
                      desc="Before = the test baseline captured before any change; After = the last test run. "
                           "'Code review' is the AI code reviewer's final verdict (a REJECTED verdict after the last "
                           "round goes to the PR description for a human)."), 24, 10),
        g.place(barchart("Tests: before vs after",
                         [engine("A", "/reporting/runs?implemented=true", [("label", "Run", "string"),
                                                         ("baseline_passed", "Passing before", "number"),
                                                         ("final_passed", "Passing after", "number"),
                                                         ("new_failures", "New failures", "number")])],
                         x="Run", transformations=None), 12, 9),
        g.place(barchart("Planned vs actual",
                         [engine("A", "/reporting/runs?implemented=true", [("label", "Run", "string"),
                                                         ("planned_tests", "Tests planned", "number"),
                                                         ("actual_tests", "Tests written", "number"),
                                                         ("planned_files", "Files planned", "number"),
                                                         ("actual_files", "Files changed", "number")])],
                         x="Run", transformations=None,
                         desc="How closely the implementation followed the approved plan."), 12, 9),
        g.row("Analysis quality"),
        g.place(barchart("Risk score per run",
                         [engine("A", "/reporting/runs", [("label", "Run", "string"), ("risk_score", "Risk", "number")])],
                         x="Run", transformations=[{"id": "filterByValue", "options": {
                             "type": "exclude", "match": "any", "filters": [
                                 {"fieldName": "Risk", "config": {"id": "isNull", "options": {}}}]}}],
                         overrides=[prop("Risk", color={"mode": "thresholds"},
                                         thresholds={"mode": "absolute", "steps": [
                                             {"color": GREEN, "value": None}, {"color": AMBER, "value": 40},
                                             {"color": RED, "value": 70}]})]), 12, 9),
        g.place(barchart("Analysis document reviews per run",
                         [engine("A", "/reporting/runs", [("label", "Run", "string"),
                                                         ("analysis_review_rounds", "Review rounds", "number"),
                                                         ("analysis_rejections", "Rejections", "number"),
                                                         ("docs_with_open_issues", "Docs with open issues", "number")])],
                         x="Run",
                         transformations=[{"id": "filterByValue", "options": {
                             "type": "exclude", "match": "any", "filters": [
                                 {"fieldName": "Review rounds", "config": {"id": "lowerOrEqual", "options": {"value": 0}}}]}}],
                         desc="The BMAD reviewer's rounds on the functional spec, technical design and test strategy "
                              "(runs that never reached review are left out)."),
                12, 9),
    ]
    return dashboard("ci-quality", "Change Intelligence · Code quality & tests",
                     "What the AI implementation did to the tests, how reviews went, and how closely it followed the plan.",
                     panels)


# ── 4. Services (Prometheus) ────────────────────────────────────
SERVICE_LEGEND = "{{service}} :{{port}}"


def by_service(metric: str) -> str:
    """A probe metric per service, with the port taken from the probed URL (http://host:PORT/...), so older data
    gets it too."""
    return (f'max by (service, port) (label_replace({metric}{{job="services"}}, "port", "$1", "instance", '
            f'"https?://[^/]+:([0-9]+).*"))')


def service_table_query(metric: str) -> str:
    """One row per service: its port, and the address to open it on the Mac (http://localhost:PORT)."""
    with_port = (f'label_replace({metric}{{job="services"}}, "port", "$1", "instance", "https?://[^/]+:([0-9]+).*")')
    return f'max by (service, port, url) (label_replace({with_port}, "url", "http://localhost:$1", "port", "(.+)"))'


def service_table() -> dict:
    p = table("Services and ports",
              [dict(prom("A", service_table_query("probe_success"), instant=True), format="table"),
               dict(prom("B", service_table_query("probe_duration_seconds"), instant=True), format="table")],
              desc="Every service the blackbox exporter checks, the port it listens on, and its address on this Mac. "
                   "Add a service in prometheus/prometheus.yml and it appears here.",
              transformations=[{"id": "merge", "options": {}},
                               organize({"service": "Service", "port": "Port", "url": "Open",
                                         "Value #A": "Status", "Value #B": "Response time"},
                                        exclude=["Time"],
                                        order=["service", "port", "url", "Value #A", "Value #B"])],
              overrides=[
                  prop("Status", mappings=[{"type": "value", "options": {
                      "1": {"text": "Up", "color": GREEN, "index": 0},
                      "0": {"text": "Down", "color": RED, "index": 1}}}],
                       custom__cellOptions={"type": "color-background", "mode": "basic"}),
                  prop("Response time", unit="s", decimals=3),
                  prop("Open", links=[{"title": "Open ${__value.raw}", "url": "${__value.raw}", "targetBlank": True}]),
              ],
              sort=("Service", False))
    return p


def services() -> dict:
    g = Grid()
    updown = [{"type": "value", "options": {"1": {"text": "Up", "color": GREEN, "index": 0},
                                            "0": {"text": "Down", "color": RED, "index": 1}}}]
    panels = [
        g.place(stat("Service status", [prom("A", by_service("probe_success"), SERVICE_LEGEND, instant=True)],
                     mappings=updown, color_mode="background", text_mode="value_and_name",
                     thresholds=[{"color": RED, "value": None}, {"color": GREEN, "value": 1}],
                     desc="Checked every 15 s by the blackbox exporter. The port is the one each service listens on."), 24, 4),
        g.place(service_table(), 24, 7),
        g.place(timeseries("Up over time", [prom("A", by_service("probe_success"), SERVICE_LEGEND)],
                           desc="1 = up, 0 = down."), 12, 8),
        g.place(timeseries("Response time", [prom("A", by_service("probe_duration_seconds"), SERVICE_LEGEND)], unit="s"), 12, 8),
        g.row("Engine API"),
        g.place(timeseries("Requests per second, by route",
                           [prom("A", "sum by (route) (rate(ci_http_requests_total[5m]))", "{{route}}")],
                           unit="reqps", legend="table"), 12, 9),
        g.place(timeseries("95th percentile latency, by route",
                           [prom("A", "histogram_quantile(0.95, sum by (le, route) "
                                      "(rate(ci_http_request_duration_seconds_bucket[5m])))", "{{route}}")],
                           unit="s"), 12, 9),
        g.place(stat("Server errors (5xx) / s", [prom("A", "sum(rate(ci_http_requests_total{status=~\"5..\"}[5m])) or vector(0)",
                                                      instant=True)],
                     unit="reqps", decimals=3, thresholds=[{"color": GREEN, "value": None}, {"color": RED, "value": 0.001}]),
                6, 5),
        g.place(stat("Client errors (4xx) / s", [prom("A", "sum(rate(ci_http_requests_total{status=~\"4..\"}[5m])) or vector(0)",
                                                      instant=True)],
                     unit="reqps", decimals=3, thresholds=[{"color": GREEN, "value": None}, {"color": AMBER, "value": 0.05}]),
                6, 5),
        g.place(stat("Code index age", [prom("A", "ci_index_age_seconds", instant=True)], unit="s",
                     thresholds=[{"color": GREEN, "value": None}, {"color": AMBER, "value": 86400 * 7}],
                     desc="How old the engine's code graph is. Re-index from Backstage or POST /index."), 6, 5),
        g.place(stat("Model calls via LiteLLM", [prom("A", "ci_llm_gateway_enabled", instant=True)],
                     mappings=[{"type": "value", "options": {"1": {"text": "On", "color": GREEN, "index": 0},
                                                             "0": {"text": "Off", "color": AMBER, "index": 1}}}]), 6, 5),
        g.place({"type": "bargauge", "title": "Runs by state (now)",
                 "targets": [prom("A", "ci_runs", "{{state}}", instant=True)],
                 "fieldConfig": {"defaults": {"color": {"mode": "fixed", "fixedColor": "blue"}, "min": 0},
                                 "overrides": [{"matcher": {"id": "byName", "options": k},
                                                "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": v}}]}
                                               for k, v in STATE_COLORS.items()]},
                 "options": {"orientation": "vertical", "displayMode": "basic", "showUnfilled": True,
                             "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                             "valueMode": "color", "namePlacement": "auto", "sizing": "auto"}}, 24, 8),
    ]
    return dashboard("ci-services", "Change Intelligence · Services",
                     "Are the engine, LiteLLM, Backstage and Langfuse up, and how the engine API is doing.", panels,
                     time_from="now-6h", refresh="30s")


# ── 5. Logs (Loki) ───────────────────────────────────────────────
LOG_LINES = '{service=~"$service"} |~ "(?i)$search"'
PROBLEMS = '|~ "(?i)(error|exception|traceback|fatal|panic|critical)"'


def logs() -> dict:
    g = Grid()
    templating = [
        {"type": "query", "name": "service", "label": "Service", "datasource": LOKI,
         "query": {"type": 1, "label": "service", "refId": "LokiVariableQueryEditor-VariableQuery"},
         "definition": "label_values(service)", "refresh": 2, "sort": 1, "multi": True, "includeAll": True,
         "allValue": ".+", "current": {"text": ["All"], "value": ["$__all"]}},
        {"type": "textbox", "name": "search", "label": "Search (text or regex)", "query": "",
         "current": {"text": "", "value": ""}},
    ]
    panels = [
        g.place(timeseries("Log lines, by service",
                           [logql("A", f"sum by (service) (count_over_time({LOG_LINES} [$__auto]))", "{{service}}")],
                           bars=True, stacking="normal",
                           desc="Health checks and /metrics scrapes are not collected."), 12, 8),
        g.place(timeseries("Errors, by service",
                           [logql("A", f"sum by (service) (count_over_time({LOG_LINES} {PROBLEMS} [$__auto]))",
                                  "{{service}}")],
                           bars=True, stacking="normal",
                           desc="Lines that mention error, exception, traceback, fatal, panic or critical."), 12, 8),
        g.place({"type": "logs", "title": "Errors", "targets": [logql("A", f"{LOG_LINES} {PROBLEMS}")],
                 "options": {"showTime": True, "showLabels": True, "wrapLogMessage": True, "sortOrder": "Descending",
                             "enableLogDetails": True, "dedupStrategy": "none", "prettifyLogMessage": False}}, 24, 9),
        g.place({"type": "logs", "title": "All log lines", "targets": [logql("A", LOG_LINES)],
                 "description": "Keys, tokens and passwords are masked before they are stored. Kept 14 days.",
                 "options": {"showTime": True, "showLabels": True, "wrapLogMessage": True, "sortOrder": "Descending",
                             "enableLogDetails": True, "dedupStrategy": "none", "prettifyLogMessage": False}}, 24, 16),
    ]
    return dashboard("ci-logs", "Change Intelligence · Logs",
                     "Search the logs of the engine, LiteLLM, Backstage, the localhost relay and the Docker services.",
                     panels, templating, time_from="now-6h", refresh="30s")


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for d in (llm_spend(), pipeline(), quality(), services(), logs()):
        (OUT / f"{d['uid']}.json").write_text(json.dumps(d, indent=2) + "\n")
        print("wrote", OUT / f"{d['uid']}.json")


if __name__ == "__main__":
    main()
