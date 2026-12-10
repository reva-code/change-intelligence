"""CLI: python -m changeintel {serve,index,baseline,create-demo-ticket,impact,export-traces,costs,report,
gateway-setup,gateway-status,mcp}"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def main(argv=None):
    p = argparse.ArgumentParser(prog="changeintel")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve"); s.add_argument("--host", default="127.0.0.1"); s.add_argument("--port", type=int, default=8790)
    i = sub.add_parser("index"); i.add_argument("--full", action="store_true"); i.add_argument("--no-sync", action="store_true")
    b = sub.add_parser("baseline"); b.add_argument("modules", nargs="+")
    sub.add_parser("create-demo-ticket")
    cat = sub.add_parser("catalog", help="write Backstage catalog entities generated from the graph"); cat.add_argument("out")
    q = sub.add_parser("impact", help="what is affected if I change NODE?"); q.add_argument("query"); q.add_argument("--change", default="modify")
    ex = sub.add_parser("export-traces", help="send runs (all, or --run ID) to Langfuse; safe to repeat")
    ex.add_argument("--run"); ex.add_argument("--force", action="store_true", help="send everything again")
    ex.add_argument("--reconcile", action="store_true", help="re-send only traces whose Langfuse totals differ from the engine")
    sub.add_parser("costs", help="print spending per ticket")
    rp = sub.add_parser("report", help="write a standalone HTML cost report (numbers from Langfuse)")
    rp.add_argument("--tickets", default="14,15,16,17,18"); rp.add_argument("--out", default="reports/agent-cost-report.html")
    gs = sub.add_parser("gateway-setup", help="create the LiteLLM models, per-run budget and team if missing")
    gs.add_argument("--budget", type=float, default=None, help="per-run budget in USD for a NEW budget (default 2.60)")
    sub.add_parser("gateway-status", help="show which real model each agent uses and the per-run budget (from LiteLLM)")
    sub.add_parser("mcp", help="read-only MCP server (stdio) over the running engine: code graph, impact, runs")
    a = p.parse_args(argv)

    if a.cmd == "mcp":           # stdout is the MCP channel: nothing else may print
        from .mcp_server import main as mcp_main
        mcp_main()
        return
    if a.cmd in ("gateway-setup", "gateway-status"):
        from . import llm_gateway
        from .api import Settings
        try:
            gw = llm_gateway.Gateway(Settings().data)
            if a.cmd == "gateway-setup":
                done = gw.setup(budget_usd=a.budget or llm_gateway.DEFAULT_BUDGET_USD)
                print("\n".join(done) if done else "nothing to do: everything exists (edit it in the LiteLLM UI)")
            llm_gateway.install(gw)
            from .agentic.agents import agent_config
            cfg = agent_config()
            budgets = {b["budget_id"]: b.get("max_budget") for b in (gw._req("GET", "/budget/list") or [])}
            print(f"\nLiteLLM {gw.url}/ui  team {llm_gateway.TEAM}  per-run budget {llm_gateway.BUDGET_ID} = "
                  f"${budgets.get(llm_gateway.BUDGET_ID) or 0:.2f}" + ("" if llm_gateway.enabled() else "  (CI_LLM_GATEWAY=off)"))
            for agent, m in cfg["models"].items():
                print(f"  {agent:15} {m:18} -> {cfg.get('resolved', {}).get(m, '?')}")
        except llm_gateway.GatewayError as e:
            sys.exit(str(e))
        return

    from .api import Context, Settings, create_app
    ctx = Context(Settings())
    if a.cmd == "serve":
        import uvicorn
        uvicorn.run(create_app(ctx), host=a.host, port=a.port, log_level="info")
    elif a.cmd == "index":
        if not a.no_sync:
            ctx.repo.sync()
        r = ctx.indexer.index(force_full=a.full)
        st = r["stats"]
        print(json.dumps({k: st.get(k) for k in ("files", "parsed", "cached", "nodes", "edges", "delta", "duration_s")}
                         | {"kind": r.get("kind"), "noop": r.get("noop", False), "commit": r["commit_sha"]}, indent=1))
    elif a.cmd == "baseline":
        from .testrunner import run_module_tests
        sha = ctx.repo.head()
        for m in a.modules:
            res = run_module_tests(ctx.repo.path, m)
            ctx.store.save_baseline(sha, m, res["summary"], res["results"])
            print(m, json.dumps(res["summary"]))
    elif a.cmd == "create-demo-ticket":
        t = json.loads((Path(__file__).resolve().parent.parent / "fixtures" / "demo_ticket.json").read_text())
        w = ctx.boards.create(t["type"], t["title"], t["description"], t["acceptance_criteria"], t["priority"], t["tags"])
        print(json.dumps({"id": w["id"], "title": w["title"], "url": w["url"]}, indent=1))
    elif a.cmd == "export-traces":
        from . import tracing
        if tracing.settings() is None:
            sys.exit("Langfuse is not configured (see changeintel/tracing.py)")
        if a.reconcile:
            for x in tracing.reconcile(ctx.store):
                print(f"#{x['ticket']:<5} {x['trace_id'][:8]}  {x['action']}" + (f"  (Langfuse ${x['langfuse_usd']:.4f} -> engine ${x['engine_usd']:.4f})" if "engine_usd" in x else ""))
            print("reconciled")
            return
        runs = tracing.load_runs(ctx.store)
        ids = [a.run] if a.run else [r["id"] for r in sorted(runs, key=lambda r: r["created_at"])]
        for rid in ids:
            r = tracing.export_run(ctx.store, rid, runs, force=a.force)
            print(f"run {rid}  ticket #{r['ticket_id']:<5} {r['observations']:5} observations ({r['sent']:4} new/changed sent)"
                  f"  ${r['cost_usd']:.4f}")
    elif a.cmd == "report":
        from .report import write
        out = write(ctx.store, ctx.s.data, [t.strip() for t in a.tickets.split(",") if t.strip()],
                    Path(__file__).resolve().parent.parent / a.out if not Path(a.out).is_absolute() else Path(a.out))
        print(f"wrote {out}")
    elif a.cmd == "costs":
        from . import tracing
        ov = tracing.cost_overview(ctx.store)
        print(f"Total ${ov['total_usd']:.2f} over {ov['runs']} runs ({ov['cost_basis']})  by model: "
              + ", ".join(f"{m} ${c:.2f}" for m, c in ov["by_model"].items()))
        for t in ov["tickets"]:
            print(f"  #{t['ticket_id']:<5} ${t['cost_usd']:7.4f}  (analysis ${t['analysis_usd']:.4f}, implementation "
                  f"${t['implementation_usd']:.4f})  {t['runs']} run(s)  {t['title'][:60]}")
    elif a.cmd == "catalog":
        from .catalog import write_catalog
        print(write_catalog(ctx.store.load_graph(), ctx.repo, Path(a.out)))
    elif a.cmd == "impact":
        from .impact import Seed, analyze
        g = ctx.store.load_graph()
        hits = [n for n in g.nodes.values() if a.query in n.id] or [n for n in g.nodes.values() if a.query.lower() in n.name.lower()]
        if not hits:
            sys.exit(f"no node matches {a.query!r}")
        n = sorted(hits, key=lambda n: len(n.id))[0]
        r = analyze(g, [Seed(n.id, a.change)])
        print(f"If you change {n.name} ({a.change}):  {json.dumps(r['counts'])}")
        for c in r["components"][:25]:
            print(f"  {c['level']:6} {c['name'][:60]:60} {c['module']}\n         {c['explanation'][:200]}")
        for t in r["tests"]["update"] + r["tests"]["rerun"][:10]:
            print("  test:", t["name"], "-", t["why"])
        for m in r["tests"]["missing"][:10]:
            print("  MISSING TEST:", m["name"], f"({m['coverage']})")


if __name__ == "__main__":
    main()
