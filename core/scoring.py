"""Composite score: 15 indicators -> 5 dimensions -> one score in [-1, +1].

Each indicator is mapped to [-1, +1] (positive = bullish for a momentum strategy),
dimension score = mean of its enabled indicators, composite = weighted mean of dimensions.
The LLM never does this arithmetic; it receives the finished table.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from core.indicators import compute_all

DIMENSIONS: dict[str, list[str]] = {
    "trend": ["ema_alignment", "adx_direction", "dist_ema50"],
    "momentum": ["rsi", "macd_hist", "roc10", "tsi"],
    "volume": ["cmf", "obv_slope", "mfi"],
    "volatility": ["bb_pctb", "natr", "bb_expansion"],
    "statistics": ["zscore20", "risk_adj_mom60"],
}
ALL_INDICATORS = [i for v in DIMENSIONS.values() for i in v]
MIN_BARS = 210


def _clip(x: float, lo: float = -1.0, hi: float = 1.0) -> float:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return 0.0
    return float(max(lo, min(hi, x)))


def _f(x) -> float:
    try:
        x = float(x)
        return x if math.isfinite(x) else float("nan")
    except (TypeError, ValueError):
        return float("nan")


def _overbought_curve(value: float, mid: float, scale: float, top: float, fade: float) -> float:
    """Linear above `mid`, fading back down after `top` (overbought = less attractive)."""
    if math.isnan(value):
        return 0.0
    if value > top:
        return _clip((top - mid) / scale - (value - top) / fade)
    return _clip((value - mid) / scale)


def indicator_scores(ind: pd.DataFrame) -> tuple[dict[str, float], dict[str, float]]:
    """Return (raw values, scores) for the latest bar of an indicator frame."""
    last = ind.iloc[-1]
    c = _f(last["close"])
    raw = {
        "close": c,
        "ema20": _f(last["ema20"]), "ema50": _f(last["ema50"]), "ema200": _f(last["ema200"]),
        "adx14": _f(last["adx14"]), "plus_di": _f(last["plus_di"]), "minus_di": _f(last["minus_di"]),
        "rsi14": _f(last["rsi14"]), "macd_hist": _f(last["macd_hist"]), "roc10": _f(last["roc10"]),
        "tsi": _f(last["tsi"]), "cmf20": _f(last["cmf20"]), "mfi14": _f(last["mfi14"]),
        "bb_pctb": _f(last["bb_pctb"]), "bb_width": _f(last["bb_width"]), "natr14": _f(last["natr14"]),
        "atr14": _f(last["atr14"]), "z20": _f(last["z20"]),
    }
    s: dict[str, float] = {}

    # --- trend
    align = sum([c > raw["ema20"], raw["ema20"] > raw["ema50"], raw["ema50"] > raw["ema200"]])
    s["ema_alignment"] = (align - 1.5) / 1.5
    di = raw["plus_di"] - raw["minus_di"]
    s["adx_direction"] = _clip(np.sign(di) * min(raw["adx14"] / 40.0, 1.0)) if not math.isnan(di) else 0.0
    s["dist_ema50"] = _clip(math.tanh((c / raw["ema50"] - 1) / 0.05)) if raw["ema50"] else 0.0

    # --- momentum
    s["rsi"] = _overbought_curve(raw["rsi14"], mid=50, scale=20, top=75, fade=10)
    s["macd_hist"] = _clip(math.tanh(raw["macd_hist"] / (0.5 * raw["atr14"]))) if raw["atr14"] else 0.0
    s["roc10"] = _clip(math.tanh(raw["roc10"] / 8.0))
    s["tsi"] = _clip(math.tanh(raw["tsi"] / 25.0))

    # --- volume
    s["cmf"] = _clip(math.tanh(raw["cmf20"] / 0.15))
    obv_s = ind["obv"]
    vol_avg = ind["volume"].tail(20).mean()
    if len(obv_s) > 11 and vol_avg and not math.isnan(vol_avg):
        s["obv_slope"] = _clip(math.tanh(2 * (obv_s.iloc[-1] - obv_s.iloc[-11]) / (10 * vol_avg)))
    else:
        s["obv_slope"] = 0.0
    s["mfi"] = _overbought_curve(raw["mfi14"], mid=50, scale=30, top=80, fade=10)

    # --- volatility (quality of the move, not just size)
    p = raw["bb_pctb"]
    if math.isnan(p):
        s["bb_pctb"] = 0.0
    elif p > 1.05:
        s["bb_pctb"] = _clip(1 - (p - 1.05) * 4)      # stretched above the band
    elif p >= 0.5:
        s["bb_pctb"] = _clip((p - 0.5) / 0.5)
    else:
        s["bb_pctb"] = _clip((p - 0.5) / 0.5)
    s["natr"] = _clip(1 - (raw["natr14"] - 2.5) / 3.0)  # <=2.5% ideal, >8.5% = -1
    bw_avg = ind["bb_width"].tail(20).mean()
    ret5 = c / _f(ind["close"].iloc[-6]) - 1 if len(ind) > 6 else 0.0
    if bw_avg and not math.isnan(bw_avg) and not math.isnan(raw["bb_width"]):
        s["bb_expansion"] = _clip(np.sign(ret5) * math.tanh(2 * (raw["bb_width"] / bw_avg - 1)))
    else:
        s["bb_expansion"] = 0.0

    # --- statistics
    z = raw["z20"]
    s["zscore20"] = 0.0 if math.isnan(z) else (_clip(z / 2) if z <= 2 else _clip(1 - (z - 2)))
    rets = ind["ret1"].tail(60)
    if len(ind) > 61 and rets.std() > 0:
        r60 = c / _f(ind["close"].iloc[-61]) - 1
        radj = r60 / (rets.std() * math.sqrt(60))
        raw["ret60_pct"] = 100 * r60
        raw["risk_adj_mom60"] = radj
        s["risk_adj_mom60"] = _clip(math.tanh(radj / 1.5))
    else:
        raw["ret60_pct"], raw["risk_adj_mom60"] = float("nan"), float("nan")
        s["risk_adj_mom60"] = 0.0
    if len(ind) > 21:
        raw["ret20_pct"] = 100 * (c / _f(ind["close"].iloc[-21]) - 1)
    return raw, {k: round(_clip(v), 3) for k, v in s.items()}


def score_symbol(df: pd.DataFrame, weights: dict[str, float], enabled: list[str]) -> dict:
    if df is None or len(df) < MIN_BARS:
        return {"error": f"not enough bars ({0 if df is None else len(df)}, need {MIN_BARS})"}
    ind = compute_all(df)
    raw, scores = indicator_scores(ind)
    enabled_set = set(enabled or ALL_INDICATORS)
    dims: dict[str, float] = {}
    for dim, names in DIMENSIONS.items():
        vals = [scores[n] for n in names if n in enabled_set]
        if vals:
            dims[dim] = round(float(np.mean(vals)), 3)
    w = {d: float(weights.get(d, 0)) for d in dims}
    total_w = sum(w.values()) or 1.0
    composite = sum(dims[d] * w[d] for d in dims) / total_w
    return {
        "composite": round(composite, 3),
        "dimensions": dims,
        "indicator_scores": scores,
        "raw": {k: (round(v, 4) if isinstance(v, float) and math.isfinite(v) else None) for k, v in raw.items()},
        "bars": len(df),
    }


def signal_hint(composite: float, regime: str, thresholds: dict, held: bool) -> str:
    buy_th = thresholds["buy"].get(regime, thresholds["buy"]["neutral"])
    if composite >= buy_th:
        return "BUY"
    if held and composite <= thresholds["sell"]:
        return "SELL"
    return "HOLD"


def score_universe(bars: dict[str, pd.DataFrame], weights: dict, enabled: list[str]) -> dict[str, dict]:
    return {sym: score_symbol(df, weights, enabled) for sym, df in bars.items()}
