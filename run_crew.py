"""Run one full crew cycle for one member.

    python run_crew.py --member A                # normal run (skips if market closed)
    python run_crew.py --member A --force        # run even if the market is closed (orders deferred)
    python run_crew.py --member A --dry-run      # plan + log, never send orders
    python run_crew.py --member B --approval     # park orders for approval in the web UI
    python run_crew.py --member C --mock         # offline simulator, no keys needed

Flow
  1. Start the local MCP server (stdio) for this member and load its tools.
  2. Pull all data through MCP tools: ONE batched bars call, scores, regime, news, earnings, account.
  3. Run the crew: 3 analysts in parallel -> Portfolio Manager -> Risk Manager -> Execution Trader.
  4. Safety net: if an agent skipped a tool call, the client calls build_order_plan / submit_orders
     itself; if the LLMs fail entirely, a rule-based plan is used (logged as a fallback).
  5. Write decisions.csv, run_manifest.json and one .md log per agent.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


def parse_args():
    ap = argparse.ArgumentParser(description="Run the trading crew for one member")
    ap.add_argument("--member", required=True, help="A, B or C")
    ap.add_argument("--force", action="store_true", help="run even when the market is closed")
    ap.add_argument("--dry-run", action="store_true", help="never send orders")
    ap.add_argument("--approval", action="store_true", help="require human approval in the web UI")
    ap.add_argument("--mock", action="store_true", help="use the offline mock broker")
    ap.add_argument("--symbols", help="comma list overriding the member's stock list")
    ap.add_argument("--weights", help='JSON, e.g. {"trend":0.4,"momentum":0.3,"volume":0.1,"volatility":0.1,"statistics":0.1}')
    ap.add_argument("--indicators", help="comma list of enabled indicators")
    ap.add_argument("--experiment", help="experiment tag for this run, e.g. E3")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    member_id = args.member.upper()

    # ---- runtime overrides travel to the MCP server through the environment
    if args.mock:
        os.environ["BROKER_MODE"] = "mock"
    if args.dry_run:
        os.environ["DRY_RUN"] = "1"
    if args.approval:
        os.environ["REQUIRE_APPROVAL"] = "1"
    if args.symbols:
        os.environ["SYMBOLS_OVERRIDE"] = args.symbols
    override = json.loads(os.getenv("SETTINGS_OVERRIDE_JSON") or "{}")
    if args.weights:
        override.setdefault("scoring", {})["weights"] = json.loads(args.weights)
    if args.indicators:
        override.setdefault("scoring", {})["enabled_indicators"] = [i.strip() for i in args.indicators.split(",")]
    if args.experiment:
        override["experiment_id"] = args.experiment
    if override:
        os.environ["SETTINGS_OVERRIDE_JSON"] = json.dumps(override)

    from core.broker import get_broker
    from core.config import ROOT as PROJECT_ROOT, get_member, load_settings, settings_fingerprint
    from core.execution import session_now
    from core.records import (DECISION_FIELDS, IST, append_csv, kill_switch_on, log_error, member_dir,
                              new_run_id, now_et, read_json, run_dir, write_json)

    settings = load_settings(member_id)
    if args.experiment:
        settings["experiment_id"] = args.experiment
    member = get_member(member_id)
    started = now_et()
    run_id = new_run_id(started)
    base_id, n = run_id, 2
    while (member_dir(member_id) / "runs" / run_id).exists():  # two runs in the same minute
        run_id, n = f"{base_id}-{n}", n + 1
    rdir = run_dir(member_id, run_id)
    manifest = {"run_id": run_id, "member": member_id, "experiment_id": settings["experiment_id"],
                "started_et": started.isoformat(timespec="seconds"),
                "started_ist": started.astimezone(IST).isoformat(timespec="seconds"),
                "symbols": member["symbols"], "settings": settings_fingerprint(settings), "status": "started",
                "fallbacks": [], "warnings": []}

    def finish(status: str, code: int = 0) -> int:
        manifest["status"] = status
        manifest["ended_et"] = now_et().isoformat(timespec="seconds")
        manifest["duration_s"] = round(time.time() - t0, 1)
        write_json(rdir / "run_manifest.json", manifest)
        print(f"[{member_id} {run_id}] {status} in {manifest['duration_s']}s -> {rdir}")
        return code

    t0 = time.time()
    if kill_switch_on():
        return finish("skipped_kill_switch")

    # ---- market hours gate (regular and extended sessions allowed, closed = skip)
    try:
        session = session_now(get_broker(member_id, settings))
    except Exception as e:  # noqa: BLE001
        log_error(member_id, "clock", e, run_id)
        return finish(f"error_broker: {e}", 2)
    manifest["session"] = session
    if session == "closed" and not args.force:
        return finish("skipped_market_closed")

    from crewai_tools import MCPServerAdapter
    from mcp import StdioServerParameters

    from crew.llms import build_agent_llms
    from crew.trading_crew import (CrewRun, account_summary, build_crew, earnings_table, news_table,
                                   pm_json_example, positions_table, scores_table, strategy_note,
                                   introspection_json_example)
    from core import introspection
    from core.risk import rule_based_decisions

    env = {**os.environ, "MEMBER_ID": member_id, "RUN_ID": run_id, "RUN_DIR": str(rdir),
           "PYTHONPATH": str(PROJECT_ROOT)}
    params = StdioServerParameters(command=sys.executable, args=["-m", "mcp_server.server"], env=env,
                                   cwd=str(PROJECT_ROOT))

    with MCPServerAdapter(params, connect_timeout=90) as tool_list:
        tools = {t.name: t for t in tool_list}
        manifest["mcp_tools"] = sorted(tools)

        def call(name: str, **kw) -> dict:
            out = json.loads(tools[name].run(**kw))
            if isinstance(out, dict) and out.get("error"):
                raise RuntimeError(f"{name}: {out['error']}")
            return out

        # ---- 0) housekeeping: orphan stops and unplanned shorts (deterministic, before any decision)
        try:
            manifest["reconcile"] = call("reconcile_positions")
            if any(a.get("action") == "cover_short" for a in manifest["reconcile"].get("actions", [])):
                time.sleep(3)  # let the cover fill before the account snapshot
        except Exception as e:  # noqa: BLE001
            log_error(member_id, "reconcile", e, run_id)

        # ---- 1) data through MCP (deterministic, before any LLM call)
        try:
            bars = call("get_bars_batch")
            regime = call("get_market_regime")
            account = call("get_account_and_positions")
            scores = call("compute_scores")
            news = call("get_news_sentiment")
            earnings = call("get_earnings_flags")
        except Exception as e:  # noqa: BLE001
            log_error(member_id, "data_fetch", e, run_id)
            return finish(f"error_data: {e}", 3)
        try:  # the team's memory; never blocks a run
            lessons_ev = call("get_trade_lessons")
        except Exception as e:  # noqa: BLE001
            log_error(member_id, "introspection", e, run_id)
            lessons_ev = {"per_symbol": [], "rule_flags": {"avoid": [], "caution": [], "hold": [], "why": {}},
                          "totals": {}, "group_results": {}, "memory": []}
        write_json(rdir / "market_data.json", {"bars": bars, "regime": regime, "account": account,
                                               "scores": scores, "news": news, "earnings": earnings})
        manifest["regime"] = regime["regime"]

        th = settings["scoring"]["thresholds"]
        inputs = {
            "member_name": member["name"], "member_id": member_id,
            "run_time_et": started.strftime("%a %d %b %Y %H:%M"),
            "regime_json": json.dumps({k: regime.get(k) for k in ("regime", "risk_off", "points", "size_multiplier", "notes", "detail")}, indent=1),
            "regime_label": regime["regime"], "buy_threshold": scores.get("buy_threshold"),
            "sell_threshold": th["sell"], "scores_table": scores_table(scores["rows"]),
            "n_symbols": len(member["symbols"]), "news_hours": news["hours"],
            "news_table": news_table(news["per_symbol"]), "earnings_table": earnings_table(earnings["per_symbol"]),
            "positions_table": positions_table(account["positions"]), "account_summary": account_summary(account["account"]),
            "symbols": ", ".join(member["symbols"]), "high_beta": ", ".join(member["high_beta"]),
            "pm_json_example": pm_json_example(member["symbols"]),
            "strategy_note": strategy_note(settings, regime),
            "introspection_table": introspection.evidence_table(lessons_ev) if lessons_ev.get("totals") else "(no record yet)",
            "group_table": introspection.group_table(lessons_ev),
            "lessons_memory": introspection.memory_text(lessons_ev),
            "introspection_json_example": introspection_json_example(),
        }

        # ---- 2) the crew
        run = CrewRun(member, settings, run_id, rdir, {})
        crew_ok = False
        try:
            llms, labels, warns = build_agent_llms(settings, member_id)
            manifest["llms"], manifest["warnings"] = labels, warns
            run.llm_labels = labels
            result = build_crew(run, llms, tools).kickoff(inputs=inputs)
            crew_ok = True
            usage = getattr(result, "token_usage", None)
            manifest["token_usage"] = usage.model_dump() if hasattr(usage, "model_dump") else str(usage)
        except Exception as e:  # noqa: BLE001
            log_error(member_id, "crew_kickoff", e, run_id)
            manifest["crew_error"] = str(e)[:500]

        # ---- 3) safety net
        pm_file = rdir / "pm_decisions.json"
        if not pm_file.exists():
            if not settings["execution"].get("fallback_on_llm_failure", True):
                manifest["logs"] = run.logs
                return finish("error_no_pm_decision", 4)
            held = account["positions"]
            score_map = {r["symbol"]: r for r in scores["rows"]}
            fb = rule_based_decisions(member["symbols"], score_map, regime["regime"], held, th,
                                      news["per_symbol"], note="rule-based fallback")
            run.save_pm_decisions(fb, "LLM unavailable: rule-based fallback", "rule_based_fallback")
            run.log("portfolio_manager", "Rule-based fallback decisions (LLM failed)",
                    "\n".join(f"- {d['symbol']}: {d['action']} ({d['conviction']}) {d['reason']}" for d in fb),
                    {"Why": manifest.get("crew_error", "PM output missing or invalid")})
            manifest["fallbacks"].append("pm_rule_based")

        intro_file = rdir / "introspection.json"
        intro = read_json(intro_file) or {}
        if intro and intro.get("source") == "rules":  # agent did not answer: keep the rule lessons in memory
            introspection.remember(member_id, run_id, intro.get("lessons") or [], intro.get("final") or {}, "rules",
                                   int((settings.get("introspection") or {}).get("memory_keep", 15)))
            manifest["fallbacks"].append("introspection_rules_only")
        manifest["introspection"] = {"source": intro.get("source"), "final": intro.get("final"),
                                     "lessons": intro.get("lessons")}

        plan_file = rdir / "order_plan.json"
        if not plan_file.exists():
            try:
                call("build_order_plan", veto_symbols=[])
                p = read_json(plan_file)
                p["built_by"] = "client_fallback"
                write_json(plan_file, p)
                manifest["fallbacks"].append("plan_built_by_client")
            except Exception as e:  # noqa: BLE001
                log_error(member_id, "fallback_build_plan", e, run_id)
        plan = read_json(plan_file) or {}
        if plan.get("status") == "built":
            try:
                manifest["submit_result"] = call("submit_orders", plan_id=plan["plan_id"])
                manifest["fallbacks"].append("submit_by_client")
            except Exception as e:  # noqa: BLE001
                log_error(member_id, "fallback_submit", e, run_id)
        try:
            manifest["stops"] = call("ensure_stop_losses")
        except Exception as e:  # noqa: BLE001
            log_error(member_id, "ensure_stops", e, run_id)

    # ---- 4) records
    plan = read_json(plan_file) or {}
    pm = read_json(pm_file) or {}
    final = {d["symbol"]: d for d in (plan.get("decisions") or pm.get("decisions") or [])}
    pos_qty = {p["symbol"]: p["qty"] for p in account["positions"]}
    ts = now_et().isoformat(timespec="seconds")
    for r in scores["rows"]:
        s = r["symbol"]
        d = final.get(s, {})
        sent = news["per_symbol"].get(s, {})
        append_csv(member_dir(member_id) / "decisions.csv", {
            "timestamp_et": ts, "run_id": run_id, "member": member_id, "experiment_id": settings["experiment_id"],
            "symbol": s, "stock_type": r.get("type"), "price": r.get("price"), "composite": r.get("composite"),
            "trend": r.get("trend"), "momentum": r.get("momentum"), "volume": r.get("volume"),
            "volatility": r.get("volatility"), "statistics": r.get("statistics"), "signal_hint": r.get("hint"),
            "regime": regime["regime"], "sentiment_score": sent.get("score"), "sentiment_label": sent.get("label"),
            "days_to_earnings": earnings["per_symbol"].get(s, {}).get("trading_days_to"), "held_qty": pos_qty.get(s, 0),
            "action": d.get("action", "HOLD"), "conviction": d.get("conviction"),
            "decided_by": ("risk_rule" if str(d.get("reason", "")).startswith(("RISK RULE", "RECONCILE"))
                           else "introspection" if str(d.get("reason", "")).startswith("INTROSPECTION")
                           else "strategy" if str(d.get("reason", "")).startswith("STRATEGY")
                           else "anti_churn" if str(d.get("reason", "")).startswith("ANTI-CHURN")
                           else pm.get("decided_by", "")),
            "reason": d.get("reason", ""),
        }, DECISION_FIELDS)

    manifest.update({"logs": run.logs, "pm_decided_by": pm.get("decided_by"), "pm_issues": pm.get("issues"),
                     "plan_status": plan.get("status"), "plan_summary": plan.get("summary"),
                     "plan_built_by": plan.get("built_by"), "crew_completed": crew_ok,
                     "strategy": (settings.get("strategy") or {}).get("mode", "standard"),
                     "risk_off": regime.get("risk_off")})
    status = "ok" if crew_ok and not manifest["fallbacks"] else "ok_with_fallbacks" if plan else "error"
    return finish(status, 0 if plan else 5)


if __name__ == "__main__":
    sys.exit(main())
