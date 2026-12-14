"""Local MCP server: every market-data, indicator, risk and order tool the crew can use.

Run by the CrewAI client over stdio (one server process per member run):
    MEMBER_ID=A RUN_ID=12102026-1000 python -m mcp_server.server

Design rules
- Keys are read from .env inside this process; they never pass through the LLM.
- Heavy data (300+ daily bars x 12 stocks) stays in this process. Tools return compact JSON.
- Every tool returns ONE JSON string and never raises: errors come back as {"error": ...}.
- stdout is the MCP channel, so nothing in here may print(); logs go to stderr.
"""
from __future__ import annotations

import functools
import inspect
import json
import logging
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp.server.fastmcp import FastMCP  # noqa: E402

from core import execution, introspection, market, risk, scoring  # noqa: E402
from core.broker import get_broker  # noqa: E402
from core.config import get_member, load_settings, stock_type  # noqa: E402
from core.records import log_error, new_run_id, now_et, read_json, run_dir, write_json  # noqa: E402

logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
log = logging.getLogger("mcp_server")

MEMBER_ID = os.getenv("MEMBER_ID", "A").upper()
RUN_ID = os.getenv("RUN_ID") or new_run_id()
SETTINGS = load_settings(MEMBER_ID)
MEMBER = get_member(MEMBER_ID)
RUN_DIR = Path(os.getenv("RUN_DIR") or run_dir(MEMBER_ID, RUN_ID))

mcp = FastMCP("trading-tools")
_broker = None
CACHE: dict = {"bars": {}, "prices": {}, "scores": {}, "regime": None, "sentiment": {}, "earnings": {},
               "account": None, "positions": None}


def broker():
    global _broker
    if _broker is None:
        _broker = get_broker(MEMBER_ID, SETTINGS)
    return _broker


def _clean(o):
    """Make floats JSON-safe (NaN/inf -> None) and round them."""
    if isinstance(o, float):
        return None if not math.isfinite(o) else round(o, 4)
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    return o


def tool_json(fn):
    """Wrap a tool so it always returns one JSON string and never raises."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return json.dumps(_clean(fn(*args, **kwargs)), separators=(",", ":"), default=str)
        except Exception as e:  # noqa: BLE001
            log_error(MEMBER_ID, f"mcp:{fn.__name__}", e, RUN_ID)
            return json.dumps({"error": str(e)[:400], "tool": fn.__name__})
    # the MCP schema must say the tool returns text (one JSON string), not a dict
    wrapper.__signature__ = inspect.signature(fn).replace(return_annotation=str)
    wrapper.__annotations__ = {**fn.__annotations__, "return": str}
    return wrapper


def _symbols(symbols):
    if not symbols:
        return MEMBER["symbols"]
    syms = [s.strip().upper() for s in symbols if s and s.strip()]
    bad = [s for s in syms if s not in MEMBER["symbols"]]
    if bad:
        raise ValueError(f"symbols not in member {MEMBER_ID} list: {bad}")
    return syms


# ------------------------------------------------------------------ data tools

@mcp.tool(structured_output=False)
@tool_json
def get_bars_batch(symbols: list[str] | None = None, lookback_days: int | None = None) -> dict:
    """Download daily OHLCV bars for ALL of this member's stocks plus regime ETFs in ONE batched
    Alpaca request, and cache them in the server. Returns only a short summary per symbol
    (last close, last date, bar count). Call this first in every run."""
    syms = _symbols(symbols)
    rs = SETTINGS["data"]["regime_symbols"]
    extra = [s for s in set(rs.values()) | set(SETTINGS["data"]["benchmarks"]) if s not in syms]
    days = int(lookback_days or SETTINGS["data"]["lookback_days"])
    bars = broker().get_daily_bars(syms + extra, days)
    CACHE["bars"].update(bars)
    try:
        CACHE["prices"].update(broker().get_latest_prices(syms))
    except Exception as e:  # latest trade is optional; fall back to last close
        log_error(MEMBER_ID, "get_latest_prices", e, RUN_ID)
    summary = []
    for s in syms + extra:
        df = bars.get(s)
        if df is None or df.empty:
            summary.append({"symbol": s, "error": "no data"})
            continue
        summary.append({"symbol": s, "last_close": float(df["close"].iloc[-1]), "last_date": str(df.index[-1].date()),
                        "bars": len(df), "latest_price": CACHE["prices"].get(s)})
    return {"member": MEMBER_ID, "request": "single batched StockBarsRequest", "symbols": len(syms + extra),
            "lookback_days": days, "summary": summary}


def _ensure_bars():
    if not CACHE["bars"] or any(s not in CACHE["bars"] for s in MEMBER["symbols"]):
        json.loads(get_bars_batch())


@mcp.tool(structured_output=False)
@tool_json
def compute_scores(symbols: list[str] | None = None, weights: dict[str, float] | None = None,
                   enabled_indicators: list[str] | None = None) -> dict:
    """Compute 15 technical indicators per stock, group them into 5 dimensions (trend, momentum,
    volume, volatility, statistics) scored -1..+1, and a weighted COMPOSITE score -1..+1.
    Also returns RSI, ADX, 20/60-day returns, ATR and a rule-based signal hint per stock.
    Optional: custom dimension weights or a subset of indicators (for experiments)."""
    _ensure_bars()
    syms = _symbols(symbols)
    w = weights or SETTINGS["scoring"]["weights"]
    enabled = enabled_indicators or SETTINGS["scoring"]["enabled_indicators"]
    regime = (CACHE["regime"] or {}).get("regime") or json.loads(get_market_regime()).get("regime", "neutral")
    held = {p["symbol"] for p in (CACHE["positions"] or [])}
    rows = []
    for s in syms:
        sc = scoring.score_symbol(CACHE["bars"].get(s), w, enabled)
        CACHE["scores"][s] = sc
        if "error" in sc:
            rows.append({"symbol": s, "error": sc["error"]})
            continue
        raw = sc["raw"]
        rows.append({
            "symbol": s, "type": stock_type(MEMBER, s), "price": CACHE["prices"].get(s) or raw["close"],
            "composite": sc["composite"], **sc["dimensions"],
            "rsi": raw["rsi14"], "adx": raw["adx14"], "ret20_pct": raw.get("ret20_pct"), "ret60_pct": raw.get("ret60_pct"),
            "natr_pct": raw["natr14"], "atr": raw["atr14"],
            "hint": scoring.signal_hint(sc["composite"], regime, SETTINGS["scoring"]["thresholds"], s in held),
        })
    rows.sort(key=lambda r: r.get("composite") or -9, reverse=True)
    return {"regime": regime, "weights": w, "indicators_used": len(enabled),
            "buy_threshold": SETTINGS["scoring"]["thresholds"]["buy"].get(regime), "rows": rows}


@mcp.tool(structured_output=False)
@tool_json
def get_indicator_detail(symbol: str) -> dict:
    """Full latest indicator values and the -1..+1 score of every indicator for ONE stock.
    Use it to double-check a stock before a decision."""
    s = _symbols([symbol])[0]
    if s not in CACHE["scores"]:
        compute_scores([s])
    sc = CACHE["scores"][s]
    return {"symbol": s, "composite": sc.get("composite"), "dimensions": sc.get("dimensions"),
            "indicator_scores": sc.get("indicator_scores"), "raw": sc.get("raw")}


@mcp.tool(structured_output=False)
@tool_json
def get_market_regime() -> dict:
    """Market regime (bull / neutral / bear) from SPY vs EMA50/EMA200, high-beta (SPHB) vs SPY
    leadership, QQQ trend and VIXY (volatility proxy). Includes the position-size multiplier."""
    rs = SETTINGS["data"]["regime_symbols"]
    missing = [s for s in rs.values() if s not in CACHE["bars"]]
    if missing:
        CACHE["bars"].update(broker().get_daily_bars(missing, SETTINGS["data"]["lookback_days"]))
    CACHE["regime"] = market.compute_regime(CACHE["bars"], rs, SETTINGS["regime"]["multipliers"], SETTINGS["regime"])
    return CACHE["regime"]


@mcp.tool(structured_output=False)
@tool_json
def get_news_sentiment(symbols: list[str] | None = None, hours: int | None = None) -> dict:
    """Recent news for the member's stocks (Alpaca News API, one batched call; NewsAPI optional),
    scored with VADER. Per stock: average score -1..+1, label, article count, top headline."""
    syms = _symbols(symbols)
    hrs = int(hours or SETTINGS["news"]["hours"])
    start = datetime.now(timezone.utc) - timedelta(hours=hrs)
    articles = broker().get_news(syms, start, SETTINGS["news"]["max_articles"])
    if SETTINGS["news"].get("use_newsapi") and os.getenv("NEWSAPI_KEY"):
        try:
            articles += market.newsapi_articles(syms, hrs, os.getenv("NEWSAPI_KEY"))
        except Exception as e:
            log_error(MEMBER_ID, "newsapi", e, RUN_ID)
    CACHE["sentiment"] = market.score_news(syms, articles)
    return {"hours": hrs, "articles": len(articles), "per_symbol": CACHE["sentiment"]}


@mcp.tool(structured_output=False)
@tool_json
def get_earnings_flags(symbols: list[str] | None = None) -> dict:
    """Days (trading days) until each stock's next earnings report, from config/earnings.csv.
    cut_size=true means the Risk rules will halve any new position size."""
    syms = _symbols(symbols)
    CACHE["earnings"] = market.earnings_flags(syms, now_et().date(), SETTINGS["risk"]["earnings_days_cut"])
    return {"per_symbol": CACHE["earnings"]}


@mcp.tool(structured_output=False)
@tool_json
def get_account_and_positions() -> dict:
    """Paper account equity, cash, buying power, and every open position with quantity,
    average cost, market value and unrealised P&L %. Also whether the market is open."""
    acct = broker().get_account()
    pos = broker().get_positions()
    CACHE["account"], CACHE["positions"] = acct, pos
    clock = broker().get_clock()
    return {"account": acct, "market_open": clock["is_open"], "positions": [
        {**p, "unrealized_plpc_pct": round(100 * p["unrealized_plpc"], 2),
         "weight_pct": round(100 * p["market_value"] / acct["equity"], 2) if acct["equity"] else None} for p in pos]}


# ------------------------------------------------------------------ risk + execution tools

@mcp.tool(structured_output=False)
@tool_json
def get_trade_lessons() -> dict:
    """The team's memory: this member's closed trades per stock (wins, losses, realised P&L), recent
    stop-outs, sales that were followed by a rise, same-day flips, every member's experiment results,
    rule-based AVOID / CAUTION / HOLD flags and the lessons written in earlier runs.
    Also saves introspection.json for the run (rule flags) so the risk tool always has them."""
    if CACHE["account"] is None:
        get_account_and_positions()
    if not CACHE["scores"]:
        compute_scores()
    prices = {s: CACHE["prices"].get(s) or ((CACHE["scores"].get(s) or {}).get("raw") or {}).get("close")
              for s in MEMBER["symbols"]}
    ev = introspection.build_evidence(MEMBER, SETTINGS, prices, CACHE["positions"] or [])
    path = RUN_DIR / "introspection.json"
    if not read_json(path):
        write_json(path, {"source": "rules", "evidence": ev, "lessons": ev["rule_lessons"],
                          "final": introspection.merge_flags(ev, None, MEMBER["symbols"])})
    return ev


@mcp.tool(structured_output=False)
@tool_json
def build_order_plan(veto_symbols: list[str] | None = None, caution_symbols: list[str] | None = None,
                     hold_symbols: list[str] | None = None) -> dict:
    """Turn the Portfolio Manager's saved decisions into SIZED orders using the hard risk rules.
    veto_symbols: BUYs to block. caution_symbols: new BUYs at half size (Introspection Agent).
    hold_symbols: winners whose discretionary SELL/TRIM is blocked (Introspection Agent).
    Pass empty lists when there is nothing to add. Rules applied:
    ATR stop-loss (max 5% away) and take-profit, regime size multiplier, earnings size cut, max position
    per stock, 2% cash floor, forced exits on -8% loss or collapsing score, no same-day flip-flops,
    plus this member's strategy overlay (standard, rotation or long_short).
    Optional: veto_symbols = list of symbols whose BUY must be blocked (empty list if none).
    Saves order_plan.json and returns plan_id + orders. Does NOT send any order."""
    decisions = read_json(RUN_DIR / "pm_decisions.json")
    if not decisions:
        raise RuntimeError("pm_decisions.json not found for this run. The Portfolio Manager must decide first.")
    _ensure_bars()
    if not CACHE["scores"]:
        compute_scores()
    if CACHE["regime"] is None:
        get_market_regime()
    if CACHE["account"] is None:
        get_account_and_positions()
    if not CACHE["earnings"]:
        get_earnings_flags()
    try:
        today = execution.traded_today(broker())
    except Exception as e:  # noqa: BLE001  anti-churn is best-effort; never block the plan
        log_error(MEMBER_ID, "traded_today", e, RUN_ID)
        today = {}
    # introspection flags: rule flags always apply; whatever the Risk Manager passes is added on top
    intro = (read_json(RUN_DIR / "introspection.json") or {}).get("final") or {}
    syms = set(MEMBER["symbols"])
    clean = lambda xs: {str(x).upper() for x in (xs or []) if str(x).upper() in syms}  # noqa: E731
    veto = clean(veto_symbols)
    avoid = set(intro.get("avoid", []))
    caution = clean(caution_symbols) | set(intro.get("caution", []))
    hold = clean(hold_symbols) | set(intro.get("hold", []))
    plan = risk.build_order_plan(
        member=MEMBER, settings=SETTINGS, run_id=RUN_ID, decisions=decisions["decisions"], scores=CACHE["scores"],
        prices=CACHE["prices"], positions=CACHE["positions"] or [], account=CACHE["account"],
        regime=CACHE["regime"], earnings=CACHE["earnings"], sentiment=CACHE["sentiment"],
        veto_symbols=sorted(veto), traded_today=today, caution_symbols=sorted(caution), hold_symbols=sorted(hold),
        avoid_symbols=sorted(avoid))
    plan["traded_today"] = today
    plan["built_by"] = os.getenv("PLAN_BUILT_BY", "risk_manager_agent")
    write_json(RUN_DIR / "order_plan.json", plan)
    return {"plan_id": plan["plan_id"], "summary": plan["summary"], "risk_notes": plan["risk_notes"],
            "introspection_applied": plan.get("introspection"),
            "orders": [{k: o[k] for k in ("symbol", "side", "qty", "order_kind", "est_value", "stop_loss", "take_profit", "conviction")}
                       for o in plan["orders"]],
            "skipped": plan["skipped"]}


@mcp.tool(structured_output=False)
@tool_json
def submit_orders(plan_id: str | None = None) -> dict:
    """Send the saved order plan to Alpaca (paper). Bracket orders in regular hours, limit orders
    in extended hours. If approval is required the plan is parked for the web UI instead.
    Safe to call twice: duplicate orders are rejected."""
    path = RUN_DIR / "order_plan.json"
    plan = read_json(path)
    if not plan:
        raise RuntimeError("No order_plan.json for this run. Call build_order_plan first.")
    if plan_id and plan_id != plan["plan_id"]:
        raise ValueError(f"plan_id {plan_id} does not match current plan {plan['plan_id']}")
    if not plan["orders"]:
        plan["status"] = "submitted"
        write_json(path, plan)
        return {"status": "submitted", "message": "plan has no orders (all HOLD)"}
    if SETTINGS["execution"].get("require_approval") and plan["status"] == "built":
        plan["status"] = "pending_approval"
        write_json(path, plan)
        return {"status": "pending_approval", "message": "waiting for human approval in the web UI",
                "orders": len(plan["orders"])}
    return execution.submit_plan(plan, broker(), SETTINGS, path, approved_by="auto")


@mcp.tool(structured_output=False)
@tool_json
def ensure_stop_losses() -> dict:
    """Check every open position is protected by a stop order; place a GTC stop (ATR-based, max 5%
    away, never beyond the -8% hard stop) for any unprotected shares, and raise existing stops as
    prices rise (trailing). Stocks closed in this run are skipped."""
    if not CACHE["scores"]:
        compute_scores()
    plan = read_json(RUN_DIR / "order_plan.json") or {}
    closed = [o["symbol"] for o in plan.get("orders", []) if o.get("order_kind") in ("close", "cover")]
    done = execution.ensure_stop_losses(broker(), SETTINGS, MEMBER, CACHE["scores"], RUN_ID, skip_symbols=closed)
    return {"stops_placed": [d for d in done if d.get("action") == "new_stop"],
            "stops_trailed": [d for d in done if d.get("action", "").startswith("trail")],
            "skipped_closed_this_run": closed, "count": len(done)}


@mcp.tool(structured_output=False)
@tool_json
def reconcile_positions() -> dict:
    """Housekeeping before any decision: cancel stop orders that no longer match a position
    (orphans) and cover short positions this member's strategy did not plan."""
    out = execution.reconcile(broker(), SETTINGS, MEMBER, RUN_ID)
    CACHE["account"] = CACHE["positions"] = None  # force a fresh account snapshot afterwards
    return out


@mcp.tool(structured_output=False)
@tool_json
def get_portfolio_history(period: str = "1M") -> dict:
    """Daily equity and P&L of the paper account for a period like 1W, 1M, 3M."""
    df = broker().get_portfolio_history(period)
    return {"period": period, "rows": [{"date": str(r.date), "equity": float(r.equity),
                                        "profit_loss_pct": float(r.profit_loss_pct or 0) * 100} for r in df.itertuples()]}


def main():
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
