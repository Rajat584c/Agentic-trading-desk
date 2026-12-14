"""Performance metrics shared by the EOD job, the experiment log and the report."""
from __future__ import annotations

import math
from collections import defaultdict, deque

import numpy as np
import pandas as pd


def equity_metrics(df: pd.DataFrame, capital: float) -> dict:
    """df: daily_equity rows (date, equity, spy_cum_pct, sphb_cum_pct). Returns % metrics."""
    if df is None or df.empty:
        return {}
    eq = df["equity"].astype(float)
    rets = eq.pct_change().dropna()
    peak = eq.cummax()
    dd = (eq / peak - 1).min()
    out = {
        "days": int(len(df)),
        "return_pct": round(100 * (eq.iloc[-1] / capital - 1), 2),
        "max_drawdown_pct": round(100 * float(dd), 2),
        "sharpe": round(float(rets.mean() / rets.std() * math.sqrt(252)), 2) if len(rets) > 1 and rets.std() > 0 else None,
        "best_day_pct": round(100 * float(rets.max()), 2) if len(rets) else None,
        "worst_day_pct": round(100 * float(rets.min()), 2) if len(rets) else None,
        "positive_days_pct": round(100 * float((rets > 0).mean()), 1) if len(rets) else None,
    }
    for b in ("spy", "sphb"):
        col = f"{b}_cum_pct"
        if col in df and pd.notna(df[col].iloc[-1]):
            out[f"{b}_pct"] = round(float(df[col].iloc[-1]), 2)
            out[f"alpha_vs_{b}_pct"] = round(out["return_pct"] - out[f"{b}_pct"], 2)
    return out


def window_metrics(df: pd.DataFrame, start: str, end: str | None) -> dict:
    """Metrics for an experiment window, rebased to the equity at the start of the window."""
    if df is None or df.empty:
        return {}
    d = df.copy()
    d["date"] = d["date"].astype(str)
    before = d[d["date"] < start]
    w = d[(d["date"] >= start) & ((d["date"] <= end) if end else True)]
    if w.empty:
        return {}
    base = float(before["equity"].iloc[-1]) if not before.empty else float(w["equity"].iloc[0])
    out = equity_metrics(w.assign(spy_cum_pct=np.nan, sphb_cum_pct=np.nan), base)
    for b in ("spy", "sphb"):
        col = f"{b}_close"
        if col in d:
            b0 = float(before[col].iloc[-1]) if not before.empty and pd.notna(before[col].iloc[-1]) else float(w[col].iloc[0])
            out[f"{b}_pct"] = round(100 * (float(w[col].iloc[-1]) / b0 - 1), 2)
            out[f"alpha_vs_{b}_pct"] = round(out["return_pct"] - out[f"{b}_pct"], 2)
    return out


def round_trips(fills: list[dict]) -> list[dict]:
    """FIFO-match fills into closed trades with realised P&L. Handles longs (buy then sell) and
    shorts (sell first, buy to cover); a sell with no open long lot opens a short lot."""
    lots: dict[str, deque] = defaultdict(deque)  # each lot: [signed qty, price, time, order]
    closed = []
    for f in sorted(fills, key=lambda x: x.get("filled_at_et", "")):
        s, qty, px = f["symbol"], float(f["filled_qty"]), float(f["filled_avg_price"])
        sign = 1 if f["side"] == "buy" else -1
        while qty > 1e-9 and lots[s] and (lots[s][0][0] > 0) != (sign > 0):
            lot = lots[s][0]
            q = min(qty, abs(lot[0]))
            long = lot[0] > 0
            pnl = q * (px - lot[1]) if long else q * (lot[1] - px)
            closed.append({"symbol": s, "qty": q, "direction": "long" if long else "short",
                           "entry_price": lot[1], "exit_price": px,
                           "entry_at": lot[2], "exit_at": f.get("filled_at_et", ""), "entry_order": lot[3],
                           "pnl": round(pnl, 2),
                           "return_pct": round(100 * ((px / lot[1] - 1) if long else (1 - px / lot[1])), 2)})
            lot[0] -= q if long else -q
            qty -= q
            if abs(lot[0]) <= 1e-9:
                lots[s].popleft()
        if qty > 1e-9:
            lots[s].append([sign * qty, px, f.get("filled_at_et", ""), f.get("client_order_id", "")])
    return closed


def win_rate(trips: list[dict]) -> float | None:
    return round(100 * sum(t["pnl"] > 0 for t in trips) / len(trips), 1) if trips else None
