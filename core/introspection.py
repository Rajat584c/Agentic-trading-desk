"""Introspection: the team's memory of its own trades.

Reads a member's records (fills, trades, daily equity) and turns them into evidence and rule-based
flags that the Introspection Agent reviews and the Risk Manager applies:

    AVOID    no new buys: the stock has lost money repeatedly for us
    CAUTION  new buys at reduced size: a recent stop-out or a losing record
    HOLD     block discretionary sells: a winner we keep selling too early

The agent's lessons are kept in records/member_X/introspection_memory.json, so every run starts
from what earlier runs concluded (the "learning" part). Other members' results are included too,
so each account learns from the whole group.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta

from core.metrics import round_trips
from core.records import member_dir, now_et, read_csv, read_json, write_json

DEFAULTS = {
    "lookback_days": 10,          # calendar days of trades considered "recent"
    "caution_size_mult": 0.5,     # CAUTION halves the size of new buys
    "avoid_min_losses": 2,        # AVOID needs at least this many losing round trips ...
    "avoid_min_loss_usd": 300,    # ... and at least this much realised loss on the stock
    "early_sell_gain_pct": 2.0,   # a discretionary sale counts as "too early" if the price is now this much higher
    "memory_keep": 15,            # how many past lesson entries to keep per member
}
SYSTEM_PREFIXES = ("STRATEGY", "RISK RULE", "RECONCILE", "ANTI-CHURN", "INTROSPECTION")
STOP_TYPES = ("stop", "stop_limit", "trailing_stop")


def _cfg(settings: dict | None) -> dict:
    return {**DEFAULTS, **((settings or {}).get("introspection") or {})}


def _d(ts: str) -> str:
    return (ts or "")[:10]


def experiment_results(member_id: str) -> list[dict]:
    """Return per experiment for one member, from daily_equity.csv (start = equity before its first day)."""
    rows = read_csv(member_dir(member_id) / "daily_equity.csv")
    out, prev_eq, cur = [], None, None
    for r in rows:
        exp = r.get("experiment_id") or ""
        eq = float(r["equity"])
        if exp and (cur is None or cur["experiment"] != exp):
            cur = {"experiment": exp, "start": r["date"], "end": r["date"], "start_equity": prev_eq or eq, "end_equity": eq}
            out.append(cur)
        elif exp and cur:
            cur["end"], cur["end_equity"] = r["date"], eq
        prev_eq = eq
    for c in out:
        c["return_pct"] = round(100 * (c["end_equity"] / c["start_equity"] - 1), 2) if c["start_equity"] else None
    return out


def build_evidence(member: dict, settings: dict | None, prices: dict | None = None,
                   positions: list[dict] | None = None, today: date | None = None) -> dict:
    cfg = _cfg(settings)
    mid, symbols = member["id"], member["symbols"]
    today = today or now_et().date()
    recent = str(today - timedelta(days=cfg["lookback_days"]))
    last5 = str(today - timedelta(days=7))
    prices = prices or {}
    held = {p["symbol"]: p for p in (positions or [])}

    fills = read_csv(member_dir(mid) / "fills.csv")
    trades = [t for t in read_csv(member_dir(mid) / "trades.csv")
              if t.get("mode") != "dry_run" and not str(t.get("status", "")).startswith(("error", "duplicate", "skipped"))]

    per = {s: {"symbol": s, "trips": 0, "wins": 0, "losses": 0, "pnl": 0.0, "worst_pct": 0.0,
               "stop_outs_recent": 0, "last_stop": "", "early_sells": 0, "missed_pct": [], "flip_flops": 0}
           for s in symbols}
    for t in round_trips(fills):
        p = per.get(t["symbol"])
        if not p:
            continue
        p["trips"] += 1
        p["pnl"] += t["pnl"]
        p["wins" if t["pnl"] > 0 else "losses"] += 1
        p["worst_pct"] = min(p["worst_pct"], t["return_pct"])

    for f in fills:
        p = per.get(f["symbol"])
        if p and f.get("order_type") in STOP_TYPES and _d(f.get("filled_at_et")) >= last5:
            p["stop_outs_recent"] += 1
            p["last_stop"] = max(p["last_stop"], _d(f.get("filled_at_et")))

    by_day = defaultdict(set)
    for t in trades:
        s = t["symbol"]
        p = per.get(s)
        if not p:
            continue
        by_day[(s, _d(t["timestamp_et"]))].add(t["side"])
        own_call = t.get("action") in ("SELL", "TRIM") and not str(t.get("reason", "")).startswith(SYSTEM_PREFIXES)
        if own_call and _d(t["timestamp_et"]) >= recent:
            now_px = prices.get(s)
            try:
                then_px = float(t["est_price"])
            except (TypeError, ValueError):
                continue
            if now_px and then_px and 100 * (now_px / then_px - 1) >= cfg["early_sell_gain_pct"]:
                p["early_sells"] += 1
                p["missed_pct"].append(round(100 * (now_px / then_px - 1), 1))
    for (s, day), sides in by_day.items():
        if day >= recent and {"buy", "sell"} <= sides:
            per[s]["flip_flops"] += 1

    # rule-based flags
    avoid, caution, hold, why = [], [], [], {}
    for s, p in per.items():
        p["pnl"] = round(p["pnl"], 2)
        if p["losses"] >= cfg["avoid_min_losses"] and p["pnl"] <= -cfg["avoid_min_loss_usd"]:
            avoid.append(s)
            why[s] = f"AVOID: lost money in {p['losses']} of {p['trips']} closed trades (${p['pnl']:,.0f})"
        elif p["stop_outs_recent"]:
            caution.append(s)
            why[s] = f"CAUTION: stopped out on {p['last_stop']}"
        elif p["trips"] and p["pnl"] < -150 and p["losses"] >= p["wins"]:
            caution.append(s)
            why[s] = f"CAUTION: losing record ({p['wins']} wins, {p['losses']} losses, ${p['pnl']:,.0f})"
        pos = held.get(s)
        if p["early_sells"] and pos and float(pos.get("qty", 0)) > 0 and float(pos.get("unrealized_plpc", 0)) > 0:
            hold.append(s)
            why[s] = (why.get(s, "") + "; " if s in why else "") + \
                f"HOLD: sold early {p['early_sells']} time(s), price rose up to {max(p['missed_pct'])}% afterwards"

    tot = {
        "closed_trades": sum(p["trips"] for p in per.values()),
        "wins": sum(p["wins"] for p in per.values()),
        "realised_pnl": round(sum(p["pnl"] for p in per.values()), 2),
        "early_sells": sum(p["early_sells"] for p in per.values()),
        "flip_flops": sum(p["flip_flops"] for p in per.values()),
        "stop_outs_recent": sum(p["stop_outs_recent"] for p in per.values()),
    }
    lessons = []
    if tot["early_sells"] >= 3:
        lessons.append(f"We sold or trimmed {tot['early_sells']} positions in the last {cfg['lookback_days']} days that then "
                       f"rose {cfg['early_sell_gain_pct']}% or more: protect winners instead of trimming them.")
    if tot["flip_flops"]:
        lessons.append(f"{tot['flip_flops']} same-day buy-and-sell flips in the last {cfg['lookback_days']} days: they only cost spread.")
    if avoid:
        lessons.append(f"Repeated losers for us: {', '.join(avoid)}. No new money until their record improves.")
    if tot["stop_outs_recent"]:
        lessons.append(f"{tot['stop_outs_recent']} stop-outs in the last week: re-enter those names only at smaller size.")

    group = {}
    for other in ("A", "B", "C"):
        try:
            group[other] = experiment_results(other)
        except Exception:  # noqa: BLE001  another member's file may be missing
            group[other] = []

    return {"member": mid, "as_of": str(today), "lookback_days": cfg["lookback_days"], "totals": tot,
            "per_symbol": [p for p in per.values() if p["trips"] or p["stop_outs_recent"] or p["early_sells"]],
            "rule_flags": {"avoid": avoid, "caution": caution, "hold": hold, "why": why},
            "rule_lessons": lessons, "group_results": group,
            "memory": load_memory(mid)[-3:]}


def evidence_table(ev: dict) -> str:
    rows = ev.get("per_symbol") or []
    if not rows:
        return "(no closed trades yet)"
    why = ev["rule_flags"]["why"]
    lines = ["| Symbol | Closed trades | Wins | Losses | Realised P&L | Worst trade | Stop-outs (7d) | Sold too early | Rule flag |",
             "|---|---|---|---|---|---|---|---|---|"]
    for p in sorted(rows, key=lambda r: r["pnl"]):
        early = f"{p['early_sells']} (up to +{max(p['missed_pct'])}%)" if p["early_sells"] else "0"
        lines.append(f"| {p['symbol']} | {p['trips']} | {p['wins']} | {p['losses']} | ${p['pnl']:,.0f} | {p['worst_pct']:.1f}% | "
                     f"{p['stop_outs_recent']} | {early} | {why.get(p['symbol'], '-')} |")
    t = ev["totals"]
    lines.append("")
    lines.append(f"Totals: {t['closed_trades']} closed trades, {t['wins']} winners, realised ${t['realised_pnl']:,.0f}; "
                 f"{t['early_sells']} early sells, {t['flip_flops']} same-day flips, {t['stop_outs_recent']} recent stop-outs.")
    return "\n".join(lines)


def group_table(ev: dict) -> str:
    lines = ["| Member | Experiment | Days | Return |", "|---|---|---|---|"]
    for m, exps in (ev.get("group_results") or {}).items():
        for e in exps:
            lines.append(f"| {m} | {e['experiment']} | {e['start']} to {e['end']} | {e['return_pct']:+.2f}% |")
    return "\n".join(lines) if len(lines) > 2 else "(no results yet)"


def memory_text(ev: dict) -> str:
    mem = ev.get("memory") or []
    if not mem:
        return "(no earlier lessons yet)"
    out = []
    for m in mem:
        out.append(f"- {m.get('run_id')}: " + " | ".join(m.get("lessons") or []))
    return "\n".join(out)


# ------------------------------------------------------------------ memory + final flags

def memory_path(member_id: str):
    return member_dir(member_id) / "introspection_memory.json"


def load_memory(member_id: str) -> list[dict]:
    return read_json(memory_path(member_id), []) or []


def remember(member_id: str, run_id: str, lessons: list[str], final: dict, source: str, keep: int = 15) -> None:
    mem = [m for m in load_memory(member_id) if m.get("run_id") != run_id]
    mem.append({"run_id": run_id, "at_et": now_et().isoformat(timespec="seconds"), "source": source,
                "lessons": lessons[:5], "avoid": final.get("avoid", []), "caution": final.get("caution", []),
                "hold": final.get("hold", [])})
    write_json(memory_path(member_id), mem[-keep:])


def merge_flags(ev: dict, agent: dict | None, symbols: list[str]) -> dict:
    """Rule flags always apply; the agent may add names to any list but never remove a rule flag."""
    rf = ev["rule_flags"]
    agent = agent or {}
    pick = lambda key: [s.upper() for s in (agent.get(key) or []) if str(s).upper() in symbols]  # noqa: E731
    avoid = sorted(set(rf["avoid"]) | set(pick("avoid_symbols")))
    caution = sorted((set(rf["caution"]) | set(pick("caution_symbols"))) - set(avoid))
    hold = sorted(set(rf["hold"]) | set(pick("hold_symbols")))
    return {"avoid": avoid, "caution": caution, "hold": hold}
