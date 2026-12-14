"""End-of-day job (16:15 ET): official P&L from Alpaca + benchmarks -> deliverable #2.

    python -m jobs.eod              # all members
    python -m jobs.eod --member B   # one member

Writes per member: daily_equity.csv (rebuilt each day from Alpaca portfolio history),
positions_eod.csv (appended), fills.csv (new fills appended, de-duplicated).
Writes records/group_daily.csv with the combined group equity.
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.broker import get_broker  # noqa: E402
from core.config import RECORDS_DIR, load_members, load_settings  # noqa: E402
from core.records import FILL_FIELDS, ET, append_csv, log_error, member_dir, now_et, read_csv, write_csv  # noqa: E402

EQUITY_FIELDS = ["date", "equity", "daily_pct", "cum_pct", "spy_close", "spy_cum_pct", "sphb_close",
                 "sphb_cum_pct", "alpha_vs_spy_pct", "alpha_vs_sphb_pct", "experiment_id"]
POS_FIELDS = ["date", "symbol", "qty", "avg_entry_price", "current_price", "market_value", "unrealized_pl",
              "unrealized_plpc_pct", "weight_pct"]


def project_start(member_id: str, settings: dict) -> str | None:
    if settings["project"].get("start_date"):
        return str(settings["project"]["start_date"])
    trades = [t for t in read_csv(member_dir(member_id) / "trades.csv") if t.get("mode") != "dry_run"]
    return min(t["timestamp_et"][:10] for t in trades) if trades else None


def experiment_for(member_id: str, day: str) -> str:
    """Which experiment was active for this member on this day (from experiments.csv)."""
    for e in reversed(read_csv(RECORDS_DIR / "experiments" / "experiments.csv")):
        if member_id in e.get("members", "") and e["start_date"] <= day and (not e.get("end_date") or day <= e["end_date"]):
            return e["exp_id"]
    return ""


def run_member(member_id: str) -> dict:
    settings = load_settings(member_id)
    broker = get_broker(member_id, settings)
    mdir = member_dir(member_id)
    today = now_et().date()
    capital = float(settings["project"]["initial_capital"])

    # 1) positions snapshot
    acct = broker.get_account()
    for p in broker.get_positions():
        append_csv(mdir / "positions_eod.csv", {
            "date": str(today), **p, "unrealized_plpc_pct": round(100 * p["unrealized_plpc"], 2),
            "weight_pct": round(100 * p["market_value"] / acct["equity"], 2) if acct["equity"] else ""}, POS_FIELDS)

    # 2) fills since yesterday (de-duplicated by order id)
    seen = {f["alpaca_order_id"] for f in read_csv(mdir / "fills.csv")}
    new_fills = 0
    for o in broker.get_closed_orders(datetime.now(ET) - timedelta(days=45)):
        if o["id"] in seen:
            continue
        ts = pd.Timestamp(o["filled_at"])
        ts = ts.tz_convert(ET) if ts.tzinfo else ts.tz_localize(ET)
        append_csv(mdir / "fills.csv", {
            "filled_at_et": ts.isoformat(), "member": member_id, "symbol": o["symbol"], "side": o["side"],
            "filled_qty": o["filled_qty"], "filled_avg_price": o["filled_avg_price"],
            "filled_value": round(o["filled_qty"] * o["filled_avg_price"], 2), "order_type": o["type"],
            "order_class": o.get("order_class", ""), "client_order_id": o["client_order_id"],
            "alpaca_order_id": o["id"], "status": o["status"]}, FILL_FIELDS)
        new_fills += 1

    # 3) daily equity vs SPY / SPHB from the start of the project window
    start = project_start(member_id, settings)
    hist = broker.get_portfolio_history("3M")
    hist["date"] = hist["date"].astype(str)
    if start:
        hist = hist[hist["date"] >= str((pd.Timestamp(start) - pd.offsets.BDay(1)).date())]  # baseline day
    bench = broker.get_daily_bars(settings["data"]["benchmarks"], 120)
    rows = []
    prev_eq = None
    for r in hist.itertuples():
        row = {"date": r.date, "equity": round(float(r.equity), 2)}
        row["daily_pct"] = round(100 * (row["equity"] / prev_eq - 1), 3) if prev_eq else 0.0
        row["cum_pct"] = round(100 * (row["equity"] / capital - 1), 3)
        prev_eq = row["equity"]
        rows.append(row)
    # Alpaca's 1D history can omit the current session until the next day: add today from the live account
    today_s = str(today)
    spy_df = bench.get("SPY")
    traded_today = spy_df is not None and any(str(d.date()) == today_s for d in spy_df.index)
    if traded_today and (not start or today_s >= start) and (not rows or rows[-1]["date"] != today_s):
        eq_now = round(float(acct["equity"]), 2)
        rows.append({"date": today_s, "equity": eq_now,
                     "daily_pct": round(100 * (eq_now / prev_eq - 1), 3) if prev_eq else 0.0,
                     "cum_pct": round(100 * (eq_now / capital - 1), 3)})
    for b, key in (("SPY", "spy"), ("SPHB", "sphb")):
        df = bench.get(b)
        if df is None or not rows:
            continue
        closes = {str(d.date()): float(c) for d, c in df["close"].items()}
        base = None
        for row in rows:
            c = closes.get(row["date"])
            row[f"{key}_close"] = c
            if c is not None and base is None:
                base = c
            row[f"{key}_cum_pct"] = round(100 * (c / base - 1), 3) if c and base else ""
            if row[f"{key}_cum_pct"] != "":
                row[f"alpha_vs_{key}_pct"] = round(row["cum_pct"] - row[f"{key}_cum_pct"], 3)
    for row in rows:
        row["experiment_id"] = experiment_for(member_id, row["date"])
    write_csv(mdir / "daily_equity.csv", rows, EQUITY_FIELDS)
    last = rows[-1] if rows else {}
    return {"member": member_id, "equity": acct["equity"], "cum_pct": last.get("cum_pct"),
            "spy_cum_pct": last.get("spy_cum_pct"), "sphb_cum_pct": last.get("sphb_cum_pct"), "new_fills": new_fills}


def group_summary(member_ids: list[str]) -> None:
    frames = []
    for m in member_ids:
        rows = read_csv(member_dir(m) / "daily_equity.csv")
        if rows:
            df = pd.DataFrame(rows)[["date", "equity", "spy_cum_pct", "sphb_cum_pct"]].rename(columns={"equity": f"{m}_equity"})
            frames.append(df)
    if not frames:
        return
    g = frames[0]
    for f in frames[1:]:
        g = g.merge(f.drop(columns=["spy_cum_pct", "sphb_cum_pct"]), on="date", how="outer")
    eq_cols = [c for c in g.columns if c.endswith("_equity")]
    g[eq_cols] = g[eq_cols].apply(pd.to_numeric, errors="coerce")
    g = g.sort_values("date")
    g["group_equity"] = g[eq_cols].sum(axis=1, min_count=1)
    capital = 100000.0 * len(eq_cols)
    g["group_cum_pct"] = (100 * (g["group_equity"] / capital - 1)).round(3)
    g.to_csv(RECORDS_DIR / "group_daily.csv", index=False)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--member")
    args = ap.parse_args()
    members = [args.member.upper()] if args.member else list(load_members())
    ok = True
    for m in members:
        try:
            print(run_member(m))
        except Exception as e:  # noqa: BLE001
            ok = False
            log_error(m, "eod", e)
            print(f"[{m}] EOD failed: {e}")
    group_summary(list(load_members()))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
