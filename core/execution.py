"""Order execution: sends an order plan to the broker and writes trades.csv.

Used by the MCP tool `submit_orders` and by the web UI's Approve button.
Idempotent: client_order_id = member-run-symbol-side, so a repeated call cannot double-buy.
"""
from __future__ import annotations

from datetime import time as dtime

from core.config import load_settings
from core.records import (IST, TRADE_FIELDS, append_csv, kill_switch_on, log_error, member_dir, now_et,
                          read_json, write_json)


def session_now(broker) -> str:
    """'regular', 'extended' or 'closed' (holidays come from the broker clock)."""
    clock = broker.get_clock()
    if clock["is_open"]:
        return "regular"
    t = now_et()
    if t.weekday() < 5 and (dtime(4, 0) <= t.time() < dtime(9, 30) or dtime(16, 0) <= t.time() < dtime(20, 0)):
        return "extended"
    return "closed"


def _trade_row(plan: dict, o: dict, mode: str, order_type: str, limit_price=None) -> dict:
    ts = now_et()
    return {
        "timestamp_et": ts.isoformat(timespec="seconds"), "timestamp_ist": ts.astimezone(IST).isoformat(timespec="seconds"),
        "run_id": plan["run_id"], "member": plan["member"], "experiment_id": plan.get("experiment_id"),
        "symbol": o["symbol"], "side": o["side"], "qty": o["qty"], "order_type": order_type,
        "limit_price": limit_price or "", "stop_loss": o.get("stop_loss") or "", "take_profit": o.get("take_profit") or "",
        "est_price": o["est_price"], "est_value": o["est_value"], "composite_score": o.get("composite"),
        "regime": plan.get("regime"), "sentiment": o.get("sentiment"), "action": o["action"],
        "conviction": o.get("conviction"), "reason": o.get("reason", "")[:300],
        "client_order_id": o["client_order_id"], "alpaca_order_id": o.get("broker_order_id", ""),
        "status": o["status"], "mode": mode,
    }


def submit_plan(plan: dict, broker, settings: dict, plan_path=None, approved_by: str = "auto") -> dict:
    ex = settings["execution"]
    if plan.get("status") in ("submitted", "dry_run"):
        return {"status": plan["status"], "message": "plan already processed", "orders": plan["orders"]}
    if kill_switch_on() or not ex.get("trading_enabled", True):
        plan["status"] = "blocked_kill_switch"
        if plan_path:
            write_json(plan_path, plan)
        return {"status": plan["status"], "message": "trading disabled (records/KILL or execution.trading_enabled=false)"}

    trades_csv = member_dir(plan["member"]) / "trades.csv"
    if ex.get("dry_run"):
        for o in plan["orders"]:
            o["status"] = "dry_run"
            append_csv(trades_csv, _trade_row(plan, o, "dry_run", o["order_kind"]), TRADE_FIELDS)
        plan["status"] = "dry_run"
        if plan_path:
            write_json(plan_path, plan)
        return {"status": "dry_run", "orders": len(plan["orders"])}

    session = session_now(broker)
    if session == "closed":
        plan["status"] = "deferred_market_closed"
        if plan_path:
            write_json(plan_path, plan)
        return {"status": plan["status"], "message": "market closed, nothing sent"}
    if session == "extended" and not ex.get("allow_extended_hours", True):
        plan["status"] = "deferred_extended_hours_disabled"
        if plan_path:
            write_json(plan_path, plan)
        return {"status": plan["status"]}

    slip = float(ex.get("ext_limit_slippage", 0.003))
    sent = failed = 0
    # long exits first (free cash), then short covers, then new shorts, then buys
    order_rank = {"close": 0, "trim": 0, "cover": 1, "short": 2, "bracket": 3}
    for o in sorted(plan["orders"], key=lambda x: order_rank.get(x["order_kind"], 3)):
        lp = None
        try:
            kind = o["order_kind"]
            if kind == "short":
                if session != "regular":
                    o["status"], otype = "skipped_extended_hours", "short_bracket"
                    append_csv(trades_csv, _trade_row(plan, o, broker.mode if broker.mode == "mock" else "paper", otype), TRADE_FIELDS)
                    continue
                ok, why = broker.can_short(o["symbol"])
                if not ok:
                    o["status"], otype = f"skipped_{why.replace(' ', '_')}", "short_bracket"
                    append_csv(trades_csv, _trade_row(plan, o, broker.mode if broker.mode == "mock" else "paper", otype), TRADE_FIELDS)
                    continue
                res, otype = broker.submit_bracket_short(o["symbol"], o["qty"], o["stop_loss"], o["take_profit"],
                                                         o["client_order_id"]), "short_bracket"
            elif session == "regular":
                if kind in ("close", "cover"):
                    res, otype = broker.close_position(o["symbol"]), f"market_{kind}"
                elif kind == "trim":
                    pos = {p["symbol"]: p for p in broker.get_positions()}.get(o["symbol"])
                    frac = o["qty"] / float(pos["qty"]) if pos else 0.5
                    res, otype = broker.close_position(o["symbol"], fraction=min(1.0, frac)), "market_trim"
                else:
                    res, otype = broker.submit_bracket(o["symbol"], o["qty"], o["stop_loss"], o["take_profit"],
                                                       o["client_order_id"]), "bracket"
            else:  # extended hours: plain limit orders only (Alpaca rule)
                if kind in ("close", "trim", "cover"):
                    broker.cancel_open_orders(o["symbol"])  # open stops lock the shares
                lp = o["est_price"] * (1 - slip) if o["side"] == "sell" else o["est_price"] * (1 + slip)
                res = broker.submit_limit(o["symbol"], o["qty"], o["side"], lp, True, o["client_order_id"])
                otype = "limit_ext"
            o["status"], o["broker_order_id"] = res.get("status", "accepted"), res.get("id", "")
            sent += 1
        except Exception as e:
            msg = str(e)
            o["status"] = "duplicate_skipped" if "client_order_id" in msg and "unique" in msg else f"error: {msg[:150]}"
            otype, lp = o["order_kind"], None
            failed += 1
            log_error(plan["member"], f"submit_order {o['symbol']}", e, plan["run_id"])
        append_csv(trades_csv, _trade_row(plan, o, broker.mode if broker.mode == "mock" else "paper", otype,
                                          round(lp, 2) if lp else None), TRADE_FIELDS)

    plan["status"] = "submitted"
    plan["submitted_at_et"] = now_et().isoformat(timespec="seconds")
    plan["session"] = session
    plan["approved_by"] = approved_by
    if plan_path:
        write_json(plan_path, plan)
    return {"status": "submitted", "session": session, "sent": sent, "failed": failed,
            "orders": [{k: o.get(k) for k in ("symbol", "side", "qty", "order_kind", "status")} for o in plan["orders"]]}


STOP_TYPES = ("stop", "stop_limit", "trailing_stop")
LEG_CLASSES = ("bracket", "oco", "oto")


def _atr(scores: dict, s: str, cur: float) -> float:
    return ((scores.get(s) or {}).get("raw") or {}).get("atr14") or cur * 0.03


def ensure_stop_losses(broker, settings: dict, member: dict, scores: dict, run_id: str,
                       skip_symbols=()) -> list[dict]:
    """1) Every held share must be covered by a protective stop: adds a GTC stop for uncovered
    quantity (e.g. shares bought with extended-hours limit orders, which cannot carry brackets).
    2) Trailing: raises existing long stops (lowers short stops) as price moves in our favour.
    Symbols closed in this run (skip_symbols) are left alone, so no stop outlives its position."""
    r = settings["risk"]
    tr = r.get("trailing") or {}
    mode = (settings.get("strategy") or {}).get("mode", "standard")
    if settings["execution"].get("dry_run"):
        return []
    out = []
    skip = {x.upper() for x in skip_symbols or []}
    open_orders = broker.get_open_orders()
    for p in broker.get_positions():
        s, qty = p["symbol"], float(p["qty"])
        if s in skip or qty == 0:
            continue
        if qty < 0 and mode != "long_short":
            continue  # unplanned shorts are covered by reconcile, never protected into permanence
        long = qty > 0
        side = "sell" if long else "buy"
        cur, avg = float(p["current_price"]), float(p["avg_entry_price"])
        atr = _atr(scores, s, cur)
        # includes bracket stop legs, which Alpaca reports as "held" while the take-profit leg is working
        stops = [o for o in open_orders if o["symbol"] == s and o["side"] == side and o["type"] in STOP_TYPES]

        # 2) trailing ratchet on existing stops
        if tr.get("enabled") and cur > 0:
            dist = min(float(tr.get("atr_mult", 2.0)) * atr, float(r.get("max_stop_pct", 1.0)) * cur)
            be = float(tr.get("breakeven_trigger_pct", 0.03))
            step = float(tr.get("min_step_pct", 0.005))
            if long:
                want = cur - dist
                if cur >= avg * (1 + be):
                    want = max(want, avg * 1.002)
                want = min(want, cur * 0.99)
            else:
                want = cur + dist
                if cur <= avg * (1 - be):
                    want = min(want, avg * 0.998)
                want = max(want, cur * 1.01)
            for o in stops:
                old = o.get("stop_price")
                if o["type"] != "stop" or not old:
                    continue
                better = want > old * (1 + step) if long else want < old * (1 - step)
                if better:
                    try:
                        broker.replace_stop(o["id"], want)
                        out.append({"symbol": s, "action": "trail", "from": round(old, 2), "to": round(want, 2)})
                    except Exception as e:  # noqa: BLE001
                        log_error(member["id"], f"trail_stop {s}", e, run_id)
                        out.append({"symbol": s, "action": "trail_failed", "error": str(e)[:150]})

        # 1) protect uncovered shares
        covered = sum(float(o["qty"]) for o in stops)
        uncovered = int(abs(qty) - covered)
        free = int(abs(float(p.get("qty_available", qty))))  # shares locked by open orders are already spoken for
        uncovered = min(uncovered, free)
        if uncovered < 1:
            continue
        dist = min(r["stop_atr_mult"] * atr, float(r.get("max_stop_pct", 1.0)) * cur)
        if long:
            stop = max(cur - dist, avg * (1 + r["hard_stop_loss_pct"]))
            stop = min(stop, cur * 0.99)
        else:
            stop = min(cur + dist, avg * (1 - r["hard_stop_loss_pct"]))
            stop = max(stop, cur * 1.01)
        coid = f"{member['id']}-{run_id}-{s}-stop"
        try:
            res = broker.submit_stop(s, uncovered, stop, coid, side=side)
            out.append({"symbol": s, "action": "new_stop", "side": side, "qty": uncovered, "stop": round(stop, 2),
                        "status": res.get("status")})
        except Exception as e:
            log_error(member["id"], f"ensure_stop {s}", e, run_id)
            out.append({"symbol": s, "action": "new_stop", "qty": uncovered, "error": str(e)[:150]})
    return out


def reconcile(broker, settings: dict, member: dict, run_id: str) -> dict:
    """Run at the start of every crew run, before any decision:
    - cancel protective stops that no longer match a position (an orphan sell-stop on a stock we
      no longer own would open a SHORT when triggered; that is how A ended up short SCCO and NDSN);
    - cover any short position the strategy did not plan (no protective buy orders, or the
      member's strategy does not allow shorts)."""
    if settings["execution"].get("dry_run"):
        return {"skipped": "dry_run"}
    mode = (settings.get("strategy") or {}).get("mode", "standard")
    session = session_now(broker)
    positions = broker.get_positions()
    orders = broker.get_open_orders()
    pos = {p["symbol"]: float(p["qty"]) for p in positions}
    actions = []

    for s in sorted({o["symbol"] for o in orders}):
        q = pos.get(s, 0.0)
        for side, have in (("sell", max(q, 0.0)), ("buy", max(-q, 0.0))):
            prot = [o for o in orders if o["symbol"] == s and o["side"] == side and o["type"] in STOP_TYPES]
            if not prot or sum(float(o["qty"]) for o in prot) <= have + 1e-9:
                continue
            # only our standalone stops are cancelled; bracket legs are one-cancels-other with their
            # take-profit and disappear with the position (or belong to an entry not filled yet)
            for o in [o for o in prot if o.get("order_class", "simple") not in LEG_CLASSES]:
                try:
                    broker.cancel_order(o["id"])
                    actions.append({"symbol": s, "action": "cancel_orphan_stop", "side": side, "qty": o["qty"],
                                    "stop": o.get("stop_price"), "position": q})
                except Exception as e:  # noqa: BLE001
                    log_error(member["id"], f"reconcile cancel {s}", e, run_id)

    trades_csv = member_dir(member["id"]) / "trades.csv"
    for p in positions:
        s, q = p["symbol"], float(p["qty"])
        if q >= 0:
            continue
        managed = any(o["symbol"] == s and o["side"] == "buy" for o in orders)
        if mode == "long_short" and managed:
            continue
        why = ("strategy does not allow shorts" if mode != "long_short" else "short has no protective buy orders")
        if session != "regular":
            actions.append({"symbol": s, "action": "cover_deferred", "qty": abs(q), "why": why + "; market not in regular hours"})
            continue
        o = {"symbol": s, "side": "buy", "qty": int(abs(q)), "action": "COVER", "order_kind": "cover",
             "est_price": float(p["current_price"]), "est_value": round(abs(q) * float(p["current_price"]), 2),
             "reason": f"RECONCILE unplanned short ({why})", "client_order_id": f"{member['id']}-{run_id}-{s}-reconcile",
             "status": "planned"}
        try:
            res = broker.close_position(s)
            o["status"], o["broker_order_id"] = res.get("status", "accepted"), res.get("id", "")
        except Exception as e:  # noqa: BLE001
            o["status"] = f"error: {str(e)[:150]}"
            log_error(member["id"], f"reconcile cover {s}", e, run_id)
        plan_stub = {"run_id": run_id, "member": member["id"], "experiment_id": settings.get("experiment_id"),
                     "regime": ""}
        append_csv(trades_csv, _trade_row(plan_stub, o, broker.mode if broker.mode == "mock" else "paper", "market_cover"),
                   TRADE_FIELDS)
        actions.append({"symbol": s, "action": "cover_short", "qty": abs(q), "why": why, "status": o["status"]})
    return {"session": session, "actions": actions}


def traded_today(broker) -> dict:
    """Symbols bought / sold (including stop-outs) today, from the broker's filled orders."""
    import pandas as pd

    from core.records import ET

    today = now_et().date()
    start = now_et().replace(hour=0, minute=0, second=0, microsecond=0)
    bought, sold = set(), set()
    for f in broker.get_closed_orders(after=start):
        try:
            ts = pd.Timestamp(f.get("filled_at"))
            ts = ts.tz_localize(ET) if ts.tzinfo is None else ts.tz_convert(ET)
        except Exception:  # noqa: BLE001
            continue
        if ts.date() != today:
            continue
        (bought if f["side"] == "buy" else sold).add(f["symbol"])
    return {"bought": sorted(bought), "sold": sorted(sold)}


def approve_pending_plan(member_id: str, plan_path, approve: bool, user: str = "ui") -> dict:
    """Called from the web UI. Re-checks settings at approval time (kill switch etc.)."""
    from core.broker import get_broker

    plan = read_json(plan_path)
    if not plan or plan.get("status") != "pending_approval":
        return {"status": "nothing to do", "plan_status": plan and plan.get("status")}
    if not approve:
        plan["status"] = "rejected"
        plan["rejected_by"] = user
        write_json(plan_path, plan)
        return {"status": "rejected"}
    settings = load_settings(member_id)
    settings["execution"]["require_approval"] = False
    plan["status"] = "built"
    return submit_plan(plan, get_broker(member_id, settings), settings, plan_path, approved_by=user)
