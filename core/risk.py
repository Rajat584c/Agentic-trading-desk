"""Deterministic risk layer: turns the Portfolio Manager's decisions into sized orders.

The Risk Manager agent calls this through the MCP tool `build_order_plan`. Hard rules here
cannot be overridden by an LLM: position caps, cash floor, ATR stops, earnings size cut,
forced exits on hard stop loss / collapsing score, and symbol whitelist.
"""
from __future__ import annotations

import math

from core.config import stock_type
from core.records import now_et
from core.scoring import signal_hint

ACTIONS = ("BUY", "HOLD", "TRIM", "SELL")


def rule_based_decisions(symbols, scores, regime, positions, thresholds, sentiment=None, note="rule-based") -> list[dict]:
    """Used when the LLM fails, and as a 'second opinion' column in decisions.csv."""
    held = {p["symbol"]: p for p in positions}
    out = []
    for s in symbols:
        sc = scores.get(s, {})
        comp = sc.get("composite")
        if comp is None:
            out.append({"symbol": s, "action": "HOLD", "conviction": 0.0, "reason": f"{note}: no score"})
            continue
        hint = signal_hint(comp, regime, thresholds, s in held)
        buy_th = thresholds["buy"].get(regime, thresholds["buy"]["neutral"])
        conv = 0.5 + 0.5 * min(1.0, max(0.0, (comp - buy_th) / max(1e-6, 1 - buy_th))) if hint == "BUY" else 0.5
        if hint == "BUY" and sentiment and sentiment.get(s, {}).get("score", 0) <= -0.4:
            hint, conv = "HOLD", 0.3
        out.append({"symbol": s, "action": hint, "conviction": round(conv, 2),
                    "reason": f"{note}: composite {comp:+.2f} vs buy threshold {buy_th:.2f} ({regime})"})
    return out


def normalise_decisions(raw: list[dict], symbols: list[str]) -> tuple[list[dict], list[str]]:
    """Keep only whitelisted symbols, valid actions, conviction in [0,1]; fill gaps with HOLD."""
    issues, seen, out = [], set(), []
    for d in raw or []:
        s = str(d.get("symbol", "")).upper().strip()
        if s not in symbols:
            issues.append(f"ignored unknown symbol {s!r}")
            continue
        if s in seen:
            continue
        a = str(d.get("action", "HOLD")).upper().strip()
        if a not in ACTIONS:
            issues.append(f"{s}: invalid action {a!r} -> HOLD")
            a = "HOLD"
        try:
            c = float(d.get("conviction", 0.5))
        except (TypeError, ValueError):
            c = 0.5
        out.append({"symbol": s, "action": a, "conviction": max(0.0, min(1.0, c)),
                    "reason": str(d.get("reason", ""))[:400]})
        seen.add(s)
    for s in symbols:
        if s not in seen:
            out.append({"symbol": s, "action": "HOLD", "conviction": 0.0, "reason": "not covered by PM -> HOLD"})
            issues.append(f"{s}: missing from PM output -> HOLD")
    return out, issues


def rank_scores(symbols: list[str], scores: dict, rs_weight: float = 0.4) -> list[dict]:
    """Rank stocks by (1-rs_weight) x composite + rs_weight x relative strength.
    Relative strength = the stock's 20-day return ranked against the member's other stocks, mapped to -1..+1."""
    rows = []
    for s in symbols:
        sc = scores.get(s) or {}
        comp = sc.get("composite")
        if comp is None:
            continue
        raw = sc.get("raw") or {}
        rows.append({"symbol": s, "composite": float(comp), "ret20": float(raw.get("ret20_pct") or 0.0)})
    if not rows:
        return []
    by_ret = sorted(rows, key=lambda x: x["ret20"])
    n = len(by_ret)
    for i, x in enumerate(by_ret):
        x["rs"] = -1 + 2 * i / (n - 1) if n > 1 else 0.0
        x["rank_score"] = round((1 - rs_weight) * x["composite"] + rs_weight * x["rs"], 4)
    rows.sort(key=lambda x: x["rank_score"], reverse=True)
    for i, x in enumerate(rows, 1):
        x["rank"] = i
    return rows


def _stop_distance(px: float, atr: float, r: dict, mult_key: str = "stop_atr_mult") -> float:
    """ATR-based stop distance, never more than max_stop_pct of the price."""
    return min(r[mult_key] * atr, r.get("max_stop_pct", 1.0) * px)


def _tp_distance(px: float, atr: float, r: dict) -> float:
    return min(r["take_profit_atr_mult"] * atr, r.get("max_take_profit_pct", 10.0) * px)


def build_order_plan(*, member: dict, settings: dict, run_id: str, decisions: list[dict], scores: dict,
                     prices: dict, positions: list[dict], account: dict, regime: dict, earnings: dict,
                     sentiment: dict, veto_symbols: list[str] | None = None,
                     conviction_overrides: dict | None = None, traded_today: dict | None = None,
                     caution_symbols: list[str] | None = None, hold_symbols: list[str] | None = None,
                     avoid_symbols: list[str] | None = None) -> dict:
    r = settings["risk"]
    st = settings.get("strategy") or {}
    mode = st.get("mode", "standard")
    ac = r.get("anti_churn") or {}
    equity = float(account["equity"])
    held = {p["symbol"]: p for p in positions if float(p["qty"]) > 0}
    shorts = {p["symbol"]: p for p in positions if float(p["qty"]) < 0}
    veto = {s.upper() for s in (veto_symbols or [])}
    overrides = {k.upper(): float(v) for k, v in (conviction_overrides or {}).items()}
    mult = float(regime.get("size_multiplier", 1.0))
    risk_off = bool(regime.get("risk_off")) or regime.get("regime") == "bear"
    caution = {x.upper() for x in (caution_symbols or [])}
    avoid = {x.upper() for x in (avoid_symbols or [])}
    hold_set = {x.upper() for x in (hold_symbols or [])}
    caution_mult = float((settings.get("introspection") or {}).get("caution_size_mult", 0.5))
    bought_today = set((traded_today or {}).get("bought", []))
    sold_today = set((traded_today or {}).get("sold", []))

    orders, skipped, notes = [], [], []
    by_sym = {d["symbol"]: dict(d) for d in decisions}
    forced: set[str] = set()

    def comp_of(s):
        return (scores.get(s) or {}).get("composite")

    def raw_of(s):
        return (scores.get(s) or {}).get("raw") or {}

    # 1) forced exits: hard rules beat any LLM decision
    for s, p in held.items():
        if s not in member["symbols"]:
            continue
        comp = comp_of(s)
        reason = None
        if float(p.get("unrealized_plpc", 0)) <= r["hard_stop_loss_pct"]:
            reason = f"hard stop: unrealised {100 * float(p['unrealized_plpc']):.1f}% <= {100 * r['hard_stop_loss_pct']:.0f}%"
        elif comp is not None and comp <= r["force_exit_score"]:
            reason = f"score collapse: composite {comp:+.2f} <= {r['force_exit_score']}"
        if reason:
            prev = by_sym.get(s, {}).get("action", "HOLD")
            by_sym[s] = {"symbol": s, "action": "SELL", "conviction": 1.0, "reason": f"RISK RULE {reason} (PM said {prev})"}
            forced.add(s)
            notes.append(f"{s}: forced exit, {reason}")

    # 1b) strategy overlay: concentrated relative-strength rotation (rule-driven, the PM can veto with SELL)
    if mode == "rotation":
        top_n, buf = int(st.get("top_n", 5)), int(st.get("exit_rank_buffer", 2))
        min_score, exit_score = float(st.get("min_score", 0.15)), float(st.get("exit_score", 0.05))
        ranked = rank_scores(member["symbols"], scores, float(st.get("rs_weight", 0.4)))
        rank_of = {x["symbol"]: x for x in ranked}

        def blocked(s):
            return (by_sym.get(s, {}).get("action") == "SELL" or s in veto
                    or (sentiment.get(s) or {}).get("score", 0) <= -0.4)

        targets = [x["symbol"] for x in ranked if x["composite"] >= min_score and not blocked(x["symbol"])][:top_n]
        for s in member["symbols"]:
            if s in forced:
                continue
            d = by_sym.get(s) or {"symbol": s, "action": "HOLD", "conviction": 0.0, "reason": ""}
            prev = f"PM said {d['action']}: {str(d.get('reason', ''))[:120]}"
            x = rank_of.get(s)
            tag = f"rank {x['rank']}, score {x['rank_score']:+.2f}, composite {x['composite']:+.2f}" if x else "no score"
            if s in targets:
                by_sym[s] = {"symbol": s, "action": "BUY", "conviction": 1.0,
                             "reason": f"STRATEGY rotation: {tag}, in top {top_n} ({prev})"}
            elif s in held:
                if x is None or x["rank"] > top_n + buf or x["composite"] < exit_score:
                    by_sym[s] = {"symbol": s, "action": "SELL", "conviction": 1.0,
                                 "reason": f"STRATEGY rotation exit: {tag}, outside top {top_n + buf} or composite < {exit_score} ({prev})"}
                elif d["action"] == "BUY":
                    by_sym[s] = {**d, "action": "HOLD", "reason": f"STRATEGY rotation: {tag}, held but not a top-{top_n} target, no adds ({prev})"}
            elif d["action"] == "BUY":
                by_sym[s] = {**d, "action": "HOLD", "reason": f"STRATEGY rotation: {tag}, not in top {top_n} ({prev})"}
        notes.append(f"rotation targets (top {top_n}): {', '.join(targets) or 'none qualify'}")

    # 1c) strategy overlay: event-driven "bounce" basket (E3). Fixed target list per member, set from the
    #     close of a high-beta crash day: the hardest-hit stocks still above their 200-day average, plus the
    #     strongest current holdings. Rules override the PM; only hard risk rules can still force an exit.
    targets_w: dict[str, float] = {}
    if mode == "bounce":
        basket = [x.upper() for x in st.get("basket", [])]
        leaders = [x.upper() for x in st.get("leaders", [])]
        targets_w = {**{x: float(st.get("leader_weight", 0.125)) for x in leaders},
                     **{x: float(st.get("basket_weight", 0.15)) for x in basket}}
        for s in member["symbols"]:
            if s in forced:
                continue
            d = by_sym.get(s) or {"symbol": s, "action": "HOLD", "conviction": 0.0, "reason": ""}
            prev = f"PM said {d['action']}: {str(d.get('reason', ''))[:120]}"
            if s in targets_w:
                role = "bounce basket" if s in basket else "leader"
                by_sym[s] = {"symbol": s, "action": "BUY", "conviction": 1.0,
                             "reason": f"STRATEGY bounce: {role}, target {100 * targets_w[s]:.1f}% of equity ({prev})"}
            elif s in held:
                by_sym[s] = {"symbol": s, "action": "SELL", "conviction": 1.0,
                             "reason": f"STRATEGY bounce: not in the final basket, exit ({prev})"}
            elif d["action"] == "BUY":
                by_sym[s] = {**d, "action": "HOLD", "reason": f"STRATEGY bounce: not in the final basket ({prev})"}
        notes.append(f"bounce basket: {', '.join(basket)}; leaders: {', '.join(leaders)}")

    # 1d) introspection: protect winners we keep selling too early (only the PM's own sell calls are blocked;
    #     hard risk rules and strategy exits still go through)
    for s in hold_set:
        d = by_sym.get(s)
        if d and d["action"] in ("SELL", "TRIM") and s in held and s not in forced \
                and not str(d.get("reason", "")).startswith("STRATEGY"):
            skipped.append({"symbol": s, "action": d["action"], "why": "introspection: winner we tend to sell too early, held"})
            by_sym[s] = {**d, "action": "HOLD",
                         "reason": f"INTROSPECTION hold: protect winner (was {d['action']}: {str(d.get('reason', ''))[:150]})"}

    # 2) anti-churn: no discretionary exit on the day of purchase (broker stops still protect the position)
    if ac.get("min_hold_days", 0) >= 1:
        for s, d in by_sym.items():
            if d["action"] in ("SELL", "TRIM") and s in held and s not in forced and s in bought_today:
                skipped.append({"symbol": s, "action": d["action"], "why": "anti-churn: bought today, minimum hold 1 day"})
                by_sym[s] = {**d, "action": "HOLD", "reason": f"ANTI-CHURN bought today -> HOLD (was {d['action']}: {str(d.get('reason', ''))[:150]})"}

    def base(s, d, side, qty, kind, px):
        sc = scores.get(s) or {}
        return {"symbol": s, "side": side, "qty": int(qty), "action": d["action"], "order_kind": kind,
                "stock_type": stock_type(member, s), "est_price": round(px, 2), "est_value": round(qty * px, 2),
                "conviction": round(d.get("conviction", 0), 2), "composite": sc.get("composite"),
                "sentiment": (sentiment.get(s) or {}).get("label", ""), "reason": d.get("reason", ""),
                "client_order_id": f"{member['id']}-{run_id}-{s}-{kind if kind in ('short', 'cover') else side}"[:120],
                "status": "planned", "stop_loss": None, "take_profit": None, "rule_notes": []}

    # 3) exits and trims of long positions first (they free up cash)
    cash_freed = 0.0
    for s, d in by_sym.items():
        if d["action"] not in ("SELL", "TRIM"):
            continue
        p = held.get(s)
        if not p:
            if s not in shorts:
                skipped.append({"symbol": s, "action": d["action"], "why": "no position to sell"})
            continue
        px = prices.get(s) or float(p["current_price"])
        qty = float(p["qty"]) if d["action"] == "SELL" else math.floor(float(p["qty"]) * r["trim_fraction"])
        if qty < 1:
            skipped.append({"symbol": s, "action": d["action"], "why": "trim size below 1 share"})
            continue
        orders.append(base(s, d, "sell", qty, "close" if d["action"] == "SELL" else "trim", px))
        cash_freed += qty * px

    # 3b) bounce mode: trim holdings that sit well above their target weight, so the basket gets its cash
    if mode == "bounce":
        for s, w in targets_w.items():
            p = held.get(s)
            if not p or s in bought_today or s in forced:
                continue
            px = prices.get(s) or float(p["current_price"])
            excess = float(p["qty"]) * px - equity * w
            if excess > 0.03 * equity:
                qty = math.floor(excess / px)
                if qty >= 1:
                    d = {"symbol": s, "action": "TRIM", "conviction": 1.0,
                         "reason": f"STRATEGY bounce: rebalance to {100 * w:.1f}% of equity"}
                    orders.append(base(s, d, "sell", qty, "trim", px))
                    cash_freed += qty * px

    # 4) short book (long_short strategy only; unplanned shorts are covered by the reconcile step)
    short_exposure = sum(abs(float(p["market_value"])) for p in shorts.values())
    covered = set()
    if mode == "long_short":
        for s, p in shorts.items():
            comp = comp_of(s)
            plpc = float(p.get("unrealized_plpc", 0))
            why = None
            if plpc <= r["hard_stop_loss_pct"]:
                why = f"RISK RULE hard stop on short: unrealised {100 * plpc:.1f}%"
            elif comp is not None and comp >= float(st.get("short_cover_score", -0.05)):
                why = f"STRATEGY cover: composite recovered to {comp:+.2f}"
            elif st.get("short_only_when", "risk_off") == "risk_off" and not risk_off:
                why = "STRATEGY cover: market no longer risk-off"
            elif by_sym.get(s, {}).get("action") == "BUY":
                why = "STRATEGY cover: PM wants to own this stock"
            if why:
                px = prices.get(s) or float(p["current_price"])
                d = {"symbol": s, "action": "COVER", "conviction": 1.0, "reason": why}
                by_sym[s] = d
                orders.append(base(s, d, "buy", abs(float(p["qty"])), "cover", px))
                covered.add(s)
                short_exposure -= abs(float(p["market_value"]))
                notes.append(f"{s}: cover short, {why}")

        allow_new = risk_off or st.get("short_only_when", "risk_off") == "always"
        room = int(st.get("max_shorts", 3)) - (len(shorts) - len(covered))
        if allow_new and room > 0:
            cands = []
            for s in member["symbols"]:
                comp = comp_of(s)
                raw = raw_of(s)
                if (s in held or s in shorts or comp is None or comp > float(st.get("short_entry_score", -0.30))
                        or float(raw.get("ret20_pct") or 0) >= 0 or by_sym.get(s, {}).get("action") == "BUY"):
                    continue
                if (earnings.get(s) or {}).get("cut_size"):
                    skipped.append({"symbol": s, "action": "SHORT", "why": "earnings too close for a new short"})
                    continue
                if s in sold_today or s in bought_today:
                    skipped.append({"symbol": s, "action": "SHORT", "why": "anti-churn: traded today"})
                    continue
                cands.append((comp, s))
            for comp, s in sorted(cands)[:room]:
                px = prices.get(s) or raw_of(s).get("close")
                atr = raw_of(s).get("atr14")
                if not px or not atr:
                    continue
                qty = math.floor(equity * float(st.get("short_weight", 0.08)) / px)
                if qty < 1 or qty * px < r["min_trade_value"]:
                    continue
                d = {"symbol": s, "action": "SHORT", "conviction": 1.0,
                     "reason": f"STRATEGY short: composite {comp:+.2f}, 20d return {raw_of(s).get('ret20_pct', 0):+.1f}%, market risk-off"
                               f" (PM said {by_sym.get(s, {}).get('action', 'HOLD')})"}
                by_sym[s] = d
                o = base(s, d, "sell", qty, "short", px)
                o["stop_loss"] = round(px + _stop_distance(px, atr, r), 2)
                o["take_profit"] = round(px - _tp_distance(px, atr, r), 2)
                o["rule_notes"] = ["short: no regime multiplier", f"stop capped at {100 * r.get('max_stop_pct', 1):.0f}%"]
                orders.append(o)
                short_exposure += qty * px
                notes.append(f"{s}: new short {qty} sh")

    # 5) buys, best ideas first, limited by the cash floor (and gross exposure when there are shorts)
    long_value = sum(float(p["market_value"]) for p in held.values())
    available = min(float(account["cash"]) + cash_freed - r["min_cash_pct"] * equity,
                    equity * (1 - r["min_cash_pct"]) - long_value + cash_freed - short_exposure)
    buys = [d for d in by_sym.values() if d["action"] == "BUY"]
    buys.sort(key=lambda d: (overrides.get(d["symbol"], d["conviction"]), comp_of(d["symbol"]) or 0), reverse=True)
    for d in buys:
        s = d["symbol"]
        if s in avoid:
            skipped.append({"symbol": s, "action": "BUY", "why": "introspection AVOID: repeated losses in our record, no new money"})
            continue
        if s in veto:
            skipped.append({"symbol": s, "action": "BUY", "why": "vetoed by Risk Manager"})
            continue
        if s in shorts:
            skipped.append({"symbol": s, "action": "BUY", "why": "short position is being covered first"})
            continue
        if ac.get("reentry_cooldown_days", 0) >= 1 and s in sold_today:
            skipped.append({"symbol": s, "action": "BUY", "why": "anti-churn: sold or stopped out today, re-entry tomorrow"})
            continue
        sc = scores.get(s) or {}
        px = prices.get(s) or (sc.get("raw") or {}).get("close")
        atr = (sc.get("raw") or {}).get("atr14")
        if not px or not atr:
            skipped.append({"symbol": s, "action": "BUY", "why": "missing price or ATR"})
            continue
        comp = sc.get("composite")
        if mode == "bounce" and s in targets_w:
            pass  # bounce names are bought because they fell; the composite floor does not apply
        elif comp is None or comp < r.get("min_buy_composite", 0.0):
            skipped.append({"symbol": s, "action": "BUY", "why": f"composite {comp} below hard floor {r.get('min_buy_composite', 0.0)}"})
            continue
        conv = overrides.get(s, d["conviction"])
        if mode == "bounce" and s in targets_w:
            target = equity * targets_w[s]
            rule_notes = [f"bounce target {100 * targets_w[s]:.1f}% (no regime multiplier)"]
        elif mode == "rotation":
            target = equity * float(st.get("target_weight", 0.18)) * mult
            rule_notes = [f"rotation target {100 * float(st.get('target_weight', 0.18)):.0f}% x regime {mult}"]
        else:
            target = equity * r["base_weight"][stock_type(member, s)] * (0.5 + 0.5 * conv) * mult
            rule_notes = [f"regime x{mult}"]
        if s in caution:
            target *= caution_mult
            rule_notes.append(f"introspection caution -> size x{caution_mult}")
        if (earnings.get(s) or {}).get("cut_size"):
            target *= r["earnings_size_mult"]
            rule_notes.append(f"earnings in {earnings[s]['trading_days_to']}d -> size x{r['earnings_size_mult']}")
        target = min(target, r["max_position_pct"] * equity)
        current = float(held[s]["qty"]) * px if s in held else 0.0
        add = target - current
        if add < r["min_trade_value"]:
            skipped.append({"symbol": s, "action": "BUY", "why": f"already near target (${current:,.0f} of ${target:,.0f})"})
            continue
        if add < px:
            skipped.append({"symbol": s, "action": "BUY", "why": f"gap to target (${add:,.0f}) is less than one share (${px:,.0f})"})
            continue
        add = min(add, available)
        qty = math.floor(add / px)
        if qty < 1 or qty * px < r["min_trade_value"]:
            skipped.append({"symbol": s, "action": "BUY", "why": f"not enough cash (available ${available:,.0f})"})
            continue
        o = base(s, d, "buy", qty, "bracket", px)
        o["conviction"] = round(conv, 2)
        sd = _stop_distance(px, atr, r)
        o["stop_loss"] = round(px - sd, 2)
        o["take_profit"] = round(px + _tp_distance(px, atr, r), 2)
        if sd < r["stop_atr_mult"] * atr:
            rule_notes.append(f"stop capped at {100 * r['max_stop_pct']:.0f}%")
        o["rule_notes"] = rule_notes
        orders.append(o)
        available -= qty * px

    return {
        "plan_id": f"{member['id']}-{run_id}",
        "run_id": run_id, "member": member["id"], "experiment_id": settings.get("experiment_id"),
        "created_at_et": now_et().isoformat(timespec="seconds"), "status": "built",
        "introspection": {"avoid": sorted(avoid), "caution": sorted(caution), "hold": sorted(hold_set),
                          "risk_manager_vetoes": sorted(veto)},
        "strategy": mode, "regime": regime.get("regime"), "risk_off": risk_off, "size_multiplier": mult,
        "equity": round(equity, 2), "cash": round(float(account["cash"]), 2),
        "orders": orders, "skipped": skipped, "risk_notes": notes, "decisions": list(by_sym.values()),
        "summary": {"buys": sum(o["order_kind"] == "bracket" for o in orders),
                    "sells": sum(o["order_kind"] in ("close", "trim") for o in orders),
                    "shorts": sum(o["order_kind"] == "short" for o in orders),
                    "covers": sum(o["order_kind"] == "cover" for o in orders),
                    "buy_value": round(sum(o["est_value"] for o in orders if o["order_kind"] == "bracket"), 2),
                    "sell_value": round(sum(o["est_value"] for o in orders if o["order_kind"] in ("close", "trim")), 2)},
    }
