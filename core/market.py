"""Market context: regime filter, news sentiment and earnings calendar."""
from __future__ import annotations

import csv
import math
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from core.config import CONFIG_DIR
from core.indicators import ema, sma

# ------------------------------------------------------------------ regime

def _ret(series: pd.Series, days: int) -> float:
    if len(series) <= days:
        return float("nan")
    return 100 * (float(series.iloc[-1]) / float(series.iloc[-1 - days]) - 1)


def compute_regime(bars: dict[str, pd.DataFrame], symbols: dict[str, str], multipliers: dict,
                   cfg: dict | None = None) -> dict:
    """Bull / neutral / bear from SPY trend, high-beta leadership and VIXY (fear proxy).

    fast=True (default since E2) adds short-term evidence so the label reacts within days:
    SPY vs EMA20, SPY 5-day return and SPHB-vs-SPY over 5 days instead of 20.
    Also returns risk_off=True when the short-term picture is clearly negative.
    """
    cfg = cfg or {}
    fast = cfg.get("fast", False)
    th = cfg.get("thresholds") or {"bull": 3, "bear": -2}
    points, notes, detail, risk_off_reasons = 0, [], {}, []

    def last(s):
        return float(s.iloc[-1]) if len(s) and not math.isnan(s.iloc[-1]) else float("nan")

    spy = bars.get(symbols["market"])
    if spy is not None and len(spy) > 200:
        c = spy["close"]
        e20, e50, e200 = last(ema(c, 20)), last(ema(c, 50)), last(ema(c, 200))
        px = last(c)
        detail["spy"] = {"close": round(px, 2), "ema20": round(e20, 2), "ema50": round(e50, 2),
                         "ema200": round(e200, 2), "ret5_pct": round(_ret(c, 5), 2), "ret20_pct": round(_ret(c, 20), 2)}
        if px > e50:
            points += 1; notes.append("SPY above EMA50")
        else:
            points -= 1; notes.append("SPY below EMA50")
        if e50 > e200:
            points += 1; notes.append("EMA50 above EMA200 (long-term uptrend)")
        else:
            points -= 1; notes.append("EMA50 below EMA200 (long-term downtrend)")
        if fast:
            if px > e20:
                points += 1; notes.append("SPY above EMA20 (short-term uptrend)")
            else:
                points -= 1; notes.append("SPY below EMA20 (short-term downtrend)")
            r5 = _ret(c, 5)
            if r5 >= cfg.get("spy_5d_up_pct", 1.0):
                points += 1; notes.append(f"SPY up {r5:.1f}% in 5 days")
            elif r5 <= cfg.get("spy_5d_down_pct", -1.5):
                points -= 1; notes.append(f"SPY down {r5:.1f}% in 5 days")
                risk_off_reasons.append(f"SPY {r5:.1f}% in 5 days")

    hb = bars.get(symbols["high_beta"])
    lb = 5 if fast else 20
    if hb is not None and spy is not None and len(hb) > lb + 1 and len(spy) > lb + 1:
        gap = _ret(hb["close"], lb) - _ret(spy["close"], lb)
        detail[f"high_beta_vs_spy_{lb}d_pct"] = round(gap, 2)
        if fast:
            if gap > 1.0:
                points += 1; notes.append(f"High beta leading SPY by {gap:.1f} pp over 5 days (risk appetite)")
            elif gap < -2.0:
                points -= 1; notes.append(f"High beta lagging SPY by {-gap:.1f} pp over 5 days (risk aversion)")
                if gap < cfg.get("high_beta_lag_risk_off_pp", -3.0):
                    risk_off_reasons.append(f"SPHB lagging SPY by {-gap:.1f} pp in 5 days")
            else:
                notes.append("High beta in line with SPY over 5 days")
        elif gap > 0:
            points += 1; notes.append("High beta leading SPY (risk appetite)")
        else:
            notes.append("High beta lagging SPY")

    q = bars.get(symbols["growth"])
    if q is not None and len(q) > 50:
        above = float(q["close"].iloc[-1]) > last(ema(q["close"], 50))
        detail["qqq_above_ema50"] = above
        notes.append("QQQ above EMA50" if above else "QQQ below EMA50")

    vx = bars.get(symbols["fear"])
    if vx is not None and len(vx) > 20:
        px, avg = float(vx["close"].iloc[-1]), last(sma(vx["close"], 20))
        detail["vixy"] = {"close": round(px, 2), "sma20": round(avg, 2)}
        if px < avg:
            points += 1; notes.append("VIXY below 20-day average (calm)")
        elif px > 1.10 * avg:
            points -= 2; notes.append("VIXY spiking >10% above average (fear)")
            risk_off_reasons.append("VIXY spike")
        else:
            points -= 1; notes.append("VIXY above 20-day average")

    label = "bull" if points >= th["bull"] else "bear" if points <= th["bear"] else "neutral"
    risk_off = bool(fast and (label == "bear" or risk_off_reasons))
    if risk_off:
        notes.append("RISK-OFF: " + (", ".join(risk_off_reasons) or "bear regime"))
    return {"regime": label, "points": points, "size_multiplier": multipliers.get(label, 1.0),
            "risk_off": risk_off, "mode": "fast" if fast else "slow", "notes": notes, "detail": detail}


# ------------------------------------------------------------------ news

_vader = None


def _analyzer():
    global _vader
    if _vader is None:
        from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer
        _vader = SentimentIntensityAnalyzer()
    return _vader


def score_news(symbols: list[str], articles: list[dict]) -> dict[str, dict]:
    an = _analyzer()
    per: dict[str, list[tuple[float, str]]] = {s: [] for s in symbols}
    for a in articles:
        text = f"{a.get('headline', '')}. {a.get('summary', '')}"
        score = an.polarity_scores(text)["compound"]
        for s in a.get("symbols", []):
            if s in per:
                per[s].append((score, a.get("headline", "")))
    out = {}
    for s, items in per.items():
        if not items:
            out[s] = {"score": 0.0, "label": "no news", "articles": 0, "top_headline": ""}
            continue
        scores = [x[0] for x in items]
        avg = float(np.mean(scores))
        top = max(items, key=lambda x: abs(x[0]))
        label = "positive" if avg >= 0.15 else "negative" if avg <= -0.15 else "neutral"
        out[s] = {"score": round(avg, 3), "label": label, "articles": len(items),
                  "negative_articles": sum(1 for x in scores if x <= -0.3), "top_headline": top[1][:160]}
    return out


def newsapi_articles(symbols: list[str], hours: int, api_key: str) -> list[dict]:
    """Optional second source (newsapi.org free tier). One query with OR-ed tickers."""
    import requests

    since = (datetime.utcnow() - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")
    r = requests.get("https://newsapi.org/v2/everything", timeout=15, params={
        "q": " OR ".join(symbols), "from": since, "language": "en", "pageSize": 100, "apiKey": api_key})
    r.raise_for_status()
    out = []
    for a in r.json().get("articles", []):
        text = f"{a.get('title', '')} {a.get('description', '')}"
        hit = [s for s in symbols if f" {s} " in f" {text} " or f"({s})" in text]
        if hit:
            out.append({"headline": a.get("title", ""), "summary": a.get("description", "") or "",
                        "symbols": hit, "source": "newsapi", "created_at": a.get("publishedAt", ""), "url": a.get("url", "")})
    return out


# ------------------------------------------------------------------ earnings

def load_earnings() -> dict[str, dict]:
    path = CONFIG_DIR / "earnings.csv"
    if not path.exists():
        return {}
    with open(path, newline="") as fh:
        return {r["symbol"].upper(): r for r in csv.DictReader(fh)}


def earnings_flags(symbols: list[str], today: date, cut_days: int) -> dict[str, dict]:
    cal = load_earnings()
    out = {}
    for s in symbols:
        row = cal.get(s)
        if not row or not row.get("next_earnings_date"):
            out[s] = {"next_earnings": None, "trading_days_to": None, "cut_size": False}
            continue
        d = date.fromisoformat(row["next_earnings_date"])
        tdays = int(np.busday_count(today, d)) if d >= today else -int(np.busday_count(d, today))
        out[s] = {"next_earnings": str(d), "trading_days_to": tdays,
                  "confirmed": row.get("confirmed", "no"), "cut_size": 0 <= tdays <= cut_days}
    return out
