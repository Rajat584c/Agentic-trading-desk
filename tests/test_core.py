"""Unit tests that need no keys and no network:  pytest -q"""
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("RECORDS_DIR", "/tmp/ta_test_records")

from core import indicators as ind  # noqa: E402
from core.config import get_member, load_settings  # noqa: E402
from core.risk import build_order_plan, normalise_decisions, rule_based_decisions  # noqa: E402
from core.scoring import score_symbol  # noqa: E402
from crew.trading_crew import extract_json, parse_pm_output  # noqa: E402


def frame(n=300, drift=0.001, seed=1):
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(drift, 0.015, n)))
    idx = pd.bdate_range("2025-01-01", periods=n)
    return pd.DataFrame({"open": close, "high": close * 1.01, "low": close * 0.99, "close": close,
                         "volume": rng.integers(1e5, 1e6, n).astype(float)}, index=idx)


def test_rsi_bounds_and_extremes():
    up = pd.Series(np.arange(1, 60, dtype=float))
    assert ind.rsi(up).iloc[-1] == pytest.approx(100.0)
    r = ind.rsi(frame()["close"]).dropna()
    assert r.between(0, 100).all()


def test_ema_matches_pandas():
    s = frame()["close"]
    assert ind.ema(s, 20).iloc[-1] == pytest.approx(s.ewm(span=20, adjust=False).mean().iloc[-1])


def test_atr_positive_and_adx_range():
    f = frame()
    assert (ind.atr(f.high, f.low, f.close).dropna() > 0).all()
    a = ind.adx(f.high, f.low, f.close).dropna()
    assert a["adx"].between(0, 100).all()


def test_score_in_range_and_trend_sign():
    s = load_settings()
    w, en = s["scoring"]["weights"], s["scoring"]["enabled_indicators"]
    bull = score_symbol(frame(drift=0.004), w, en)
    bear = score_symbol(frame(drift=-0.004), w, en)
    assert -1 <= bull["composite"] <= 1 and -1 <= bear["composite"] <= 1
    assert bull["composite"] > bear["composite"]
    assert "error" in score_symbol(frame(n=100), w, en)


def test_disabling_a_dimension_reweights():
    s = load_settings()
    only_trend = score_symbol(frame(), s["scoring"]["weights"], ["ema_alignment"])
    assert set(only_trend["dimensions"]) == {"trend"}


def test_normalise_decisions_whitelist_and_fill():
    syms = ["AAA", "BBB", "CCC"]
    out, issues = normalise_decisions([{"symbol": "aaa", "action": "buy", "conviction": 2},
                                       {"symbol": "ZZZ", "action": "BUY"}], syms)
    by = {d["symbol"]: d for d in out}
    assert by["AAA"]["action"] == "BUY"  # case-insensitive action
    assert by["AAA"]["conviction"] == 1.0 and by["CCC"]["action"] == "HOLD"
    assert any("ZZZ" in i for i in issues)


def test_parse_pm_output_handles_fences():
    raw = 'Sure!\n```json\n{"market_view":"ok","decisions":[{"symbol":"A","action":"buy","conviction":"0.7","reason":"x"}]}\n```'
    pm = parse_pm_output(raw)
    assert pm.decisions[0].action == "BUY" and pm.decisions[0].conviction == 0.7
    with pytest.raises(ValueError):
        extract_json("no json here")


def _plan(decisions, positions=None, cash=100000.0, earnings=None, regime="neutral", veto=None, composite=0.5):
    settings = load_settings("A", extra={"strategy": {"mode": "standard"}, "risk": {"max_position_pct": 0.15, "max_stop_pct": 0.05, "force_exit_score": -0.30},
                                         "regime": {"multipliers": {"bull": 1.2, "neutral": 1.0, "bear": 0.6}}})
    member = get_member("A")
    scores = {s: {"composite": composite, "raw": {"close": 100.0, "atr14": 3.0}} for s in member["symbols"]}
    prices = {s: 100.0 for s in member["symbols"]}
    pos = positions or []
    eq = cash + sum(p["market_value"] for p in pos)
    return build_order_plan(member=member, settings=settings, run_id="T", decisions=decisions, scores=scores,
                            prices=prices, positions=pos, account={"equity": eq, "cash": cash},
                            regime={"regime": regime, "size_multiplier": settings["regime"]["multipliers"][regime]},
                            earnings=earnings or {}, sentiment={}, veto_symbols=veto)


def test_buy_sizing_stops_and_caps():
    plan = _plan([{"symbol": "PLTR", "action": "BUY", "conviction": 1.0, "reason": ""},
                  {"symbol": "MSFT", "action": "BUY", "conviction": 0.0, "reason": ""}])
    o = {x["symbol"]: x for x in plan["orders"]}
    assert o["PLTR"]["qty"] == 100            # 100k * 10% * (0.5+0.5*1) * 1.0 / $100
    assert o["MSFT"]["qty"] == 37             # 100k * 7.5% * 0.5 / $100 = 37.5 -> 37
    assert o["PLTR"]["stop_loss"] == 95.0 and o["PLTR"]["take_profit"] == 112.0   # 2xATR=6% capped at 5%
    assert all(x["est_value"] <= 15000 for x in plan["orders"])


def test_bull_regime_respects_max_position():
    plan = _plan([{"symbol": "PLTR", "action": "BUY", "conviction": 1.0, "reason": ""}], regime="bull")
    assert plan["orders"][0]["qty"] == 120      # 10k * 1.2 = 12k < 15% cap


def test_earnings_cut_and_veto_and_floor():
    plan = _plan([{"symbol": "PLTR", "action": "BUY", "conviction": 1.0, "reason": ""},
                  {"symbol": "HPE", "action": "BUY", "conviction": 1.0, "reason": ""}],
                 earnings={"PLTR": {"cut_size": True, "trading_days_to": 1}}, veto=["HPE"])
    assert plan["orders"][0]["qty"] == 50
    assert any(s["symbol"] == "HPE" and "veto" in s["why"] for s in plan["skipped"])
    neg = _plan([{"symbol": "PLTR", "action": "BUY", "conviction": 1.0, "reason": ""}], composite=-0.1)
    assert not neg["orders"]


def test_cash_floor_limits_buys():
    plan = _plan([{"symbol": s, "action": "BUY", "conviction": 1.0, "reason": ""} for s in get_member("A")["symbols"]],
                 cash=20000.0)
    assert sum(o["est_value"] for o in plan["orders"]) <= 20000 - 0.02 * 20000 + 1


def test_forced_exit_and_trim():
    pos = [{"symbol": "PLTR", "qty": 100, "avg_entry_price": 110, "current_price": 100, "market_value": 10000,
            "unrealized_plpc": -0.0909},
           {"symbol": "HPE", "qty": 50, "avg_entry_price": 90, "current_price": 100, "market_value": 5000,
            "unrealized_plpc": 0.11}]
    plan = _plan([{"symbol": "PLTR", "action": "HOLD", "conviction": 0.5, "reason": ""},
                  {"symbol": "HPE", "action": "TRIM", "conviction": 0.5, "reason": ""}], positions=pos)
    o = {x["symbol"]: x for x in plan["orders"]}
    assert o["PLTR"]["order_kind"] == "close" and "hard stop" in plan["risk_notes"][0]
    assert o["HPE"]["order_kind"] == "trim" and o["HPE"]["qty"] == 25


def test_rule_based_fallback():
    th = load_settings()["scoring"]["thresholds"]
    d = rule_based_decisions(["X", "Y"], {"X": {"composite": 0.6}, "Y": {"composite": -0.5}}, "neutral",
                             [{"symbol": "Y"}], th)
    assert d[0]["action"] == "BUY" and d[1]["action"] == "SELL"


# ---------------------------------------------------------------- E2 changes

from core import execution  # noqa: E402
from core.broker import MockBroker  # noqa: E402
from core.market import compute_regime  # noqa: E402
from core.metrics import round_trips  # noqa: E402
from core.risk import rank_scores  # noqa: E402


def _settings(member="A", **extra):
    base = {"broker": {"mode": "mock"}, "execution": {"dry_run": False}}
    for k, v in extra.items():
        base[k] = v
    return load_settings(member, extra=base)


def _fresh_mock(member, settings):
    b = MockBroker(member, settings)
    b.state = {"cash": 100000.0, "positions": {}, "orders": [], "history": []}
    return b


def test_reconcile_cancels_orphan_stop_and_covers_unplanned_short():
    st = _settings("A", strategy={"mode": "standard"})
    b = _fresh_mock("A", st)
    b.state["positions"]["SCCO"] = {"qty": -26.0, "avg": 193.7}          # the short the orphan stop created
    b.submit_stop("NDSN", 12, 300.0, "A-old-NDSN-stop")                   # orphan: no NDSN position
    out = execution.reconcile(b, st, get_member("A"), "T1")
    acts = {(a["symbol"], a["action"]) for a in out["actions"]}
    assert ("NDSN", "cancel_orphan_stop") in acts and ("SCCO", "cover_short") in acts
    assert "SCCO" not in b.state["positions"] and not b.get_open_orders()


def test_reconcile_keeps_planned_short_for_long_short_member():
    st = _settings("B", strategy={"mode": "long_short"})
    b = _fresh_mock("B", st)
    b.submit_bracket_short("SNOW", 10, 999.0, 1.0, "B-T-SNOW-short")
    out = execution.reconcile(b, st, get_member("B"), "T2")
    assert out["actions"] == [] and b.state["positions"]["SNOW"]["qty"] == -10


def test_ensure_stops_skips_closed_symbols_and_trails_up():
    st = _settings("A", strategy={"mode": "standard"})
    b = _fresh_mock("A", st)
    b.submit_bracket("MSFT", 10, 1.0, 9999.0, "A-T-MSFT-buy")              # stop leg far below price
    b.state["positions"]["TEAM"] = {"qty": 5.0, "avg": 100.0}              # unprotected
    done = execution.ensure_stop_losses(b, st, get_member("A"), {}, "T3", skip_symbols=["TEAM"])
    assert not any(d["symbol"] == "TEAM" for d in done)
    trail = [d for d in done if d["symbol"] == "MSFT" and d["action"] == "trail"]
    px = b.get_latest_prices(["MSFT"])["MSFT"]
    assert trail and trail[0]["to"] >= px * 0.95 - 0.01                  # capped at 5% below price
    leg = next(o for o in b.get_open_orders(["MSFT"]))
    assert leg["stop_price"] == round(trail[0]["to"], 2)


def test_anti_churn_blocks_same_day_flip():
    pos = [{"symbol": "PLTR", "qty": 50.0, "current_price": 100.0, "market_value": 5000.0, "unrealized_plpc": -0.02,
            "avg_entry_price": 102.0}]
    settings = load_settings("A", extra={"strategy": {"mode": "standard"}, "risk": {"max_stop_pct": 0.05, "force_exit_score": -0.30}})
    member = get_member("A")
    scores = {s: {"composite": 0.5, "raw": {"close": 100.0, "atr14": 3.0}} for s in member["symbols"]}
    plan = build_order_plan(member=member, settings=settings, run_id="T", scores=scores,
                            decisions=[{"symbol": "PLTR", "action": "SELL", "conviction": 0.5, "reason": "x"},
                                       {"symbol": "HPE", "action": "BUY", "conviction": 1.0, "reason": "y"}],
                            prices={s: 100.0 for s in member["symbols"]}, positions=pos,
                            account={"equity": 100000.0, "cash": 95000.0}, regime={"regime": "neutral", "size_multiplier": 1.0},
                            earnings={}, sentiment={}, traded_today={"bought": ["PLTR"], "sold": ["HPE"]})
    assert not plan["orders"]
    whys = " ".join(x["why"] for x in plan["skipped"])
    assert "minimum hold" in whys and "re-entry" in whys


def test_rotation_holds_top_n_and_exits_laggards():
    settings = load_settings("A", extra={"strategy": {"mode": "rotation", "top_n": 5, "target_weight": 0.18},
                                         "risk": {"max_position_pct": 0.20, "max_stop_pct": 0.05, "force_exit_score": -0.30},
                                         "regime": {"multipliers": {"bull": 1.1, "neutral": 1.0, "bear": 0.8}}})
    member = get_member("A")
    comps = dict(zip(member["symbols"], [0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2, 0.1, 0.0, -0.1, -0.2]))
    scores = {s: {"composite": c, "raw": {"close": 100.0, "atr14": 2.0, "ret20_pct": 10 * c}} for s, c in comps.items()}
    laggard = member["symbols"][-1]
    pos = [{"symbol": laggard, "qty": 50.0, "current_price": 100.0, "market_value": 5000.0, "unrealized_plpc": 0.0,
            "avg_entry_price": 100.0}]
    plan = build_order_plan(member=member, settings=settings, run_id="T", scores=scores,
                            decisions=[{"symbol": s, "action": "HOLD", "conviction": 0.5, "reason": ""} for s in member["symbols"]],
                            prices={s: 100.0 for s in member["symbols"]}, positions=pos,
                            account={"equity": 100000.0, "cash": 95000.0}, regime={"regime": "neutral", "size_multiplier": 1.0},
                            earnings={}, sentiment={})
    buys = [o["symbol"] for o in plan["orders"] if o["order_kind"] == "bracket"]
    assert buys == member["symbols"][:5]
    assert all(o["qty"] == 180 for o in plan["orders"] if o["order_kind"] == "bracket")   # 18% of 100k at $100
    assert any(o["symbol"] == laggard and o["order_kind"] == "close" for o in plan["orders"])
    assert [x["symbol"] for x in rank_scores(member["symbols"], scores)][:2] == member["symbols"][:2]


def test_long_short_shorts_weakest_only_when_risk_off():
    settings = load_settings("B", extra={"strategy": {"mode": "long_short", "max_shorts": 3, "short_weight": 0.08},
                                         "risk": {"max_stop_pct": 0.05, "force_exit_score": -0.30}})
    member = get_member("B")
    comps = dict(zip(member["symbols"], [0.6, 0.5, 0.4, 0.3, 0.2, 0.1, 0.0, -0.1, -0.35, -0.45, -0.55, -0.65]))
    scores = {s: {"composite": c, "raw": {"close": 100.0, "atr14": 3.0, "ret20_pct": 20 * c}} for s, c in comps.items()}
    kw = dict(member=member, settings=settings, run_id="T", scores=scores,
              decisions=[{"symbol": s, "action": "HOLD", "conviction": 0.5, "reason": ""} for s in member["symbols"]],
              prices={s: 100.0 for s in member["symbols"]}, positions=[], account={"equity": 100000.0, "cash": 100000.0},
              earnings={}, sentiment={})
    calm = build_order_plan(regime={"regime": "neutral", "size_multiplier": 1.0, "risk_off": False}, **kw)
    assert not [o for o in calm["orders"] if o["order_kind"] == "short"]
    off = build_order_plan(regime={"regime": "bear", "size_multiplier": 0.6, "risk_off": True}, **kw)
    shorts = [o for o in off["orders"] if o["order_kind"] == "short"]
    assert [o["symbol"] for o in shorts] == member["symbols"][-1:-4:-1]   # three weakest
    assert all(o["qty"] == 80 and o["stop_loss"] == 105.0 and o["side"] == "sell" for o in shorts)
    held_short = [{"symbol": member["symbols"][8], "qty": -80.0, "current_price": 100.0, "market_value": -8000.0,
                   "unrealized_plpc": 0.01, "avg_entry_price": 101.0}]
    back = build_order_plan(regime={"regime": "bull", "size_multiplier": 1.2, "risk_off": False},
                            **{**kw, "positions": held_short})
    assert any(o["order_kind"] == "cover" and o["side"] == "buy" for o in back["orders"])


def test_mock_short_round_trip_and_metrics():
    st = _settings("B", strategy={"mode": "long_short"})
    b = _fresh_mock("B", st)
    b.submit_bracket_short("SNOW", 10, 999.0, 1.0, "B-T-SNOW-short")
    plan = {"run_id": "T", "member": "B", "orders": [{"symbol": "SNOW", "side": "buy", "qty": 10, "order_kind": "cover",
            "action": "COVER", "est_price": 1, "est_value": 10, "client_order_id": "B-T-SNOW-cover"}]}
    res = execution.submit_plan(plan, b, st)
    assert res["sent"] == 1 and "SNOW" not in b.state["positions"]
    trips = round_trips([{"symbol": "X", "side": "sell", "filled_qty": 10, "filled_avg_price": 100, "filled_at_et": "1"},
                         {"symbol": "X", "side": "buy", "filled_qty": 10, "filled_avg_price": 90, "filled_at_et": "2"},
                         {"symbol": "Y", "side": "buy", "filled_qty": 5, "filled_avg_price": 10, "filled_at_et": "1"},
                         {"symbol": "Y", "side": "sell", "filled_qty": 5, "filled_avg_price": 12, "filled_at_et": "2"}])
    by = {t["symbol"]: t for t in trips}
    assert by["X"]["pnl"] == 100 and by["X"]["direction"] == "short" and by["Y"]["pnl"] == 10


def _bars(path_fn, n=260):
    idx = pd.bdate_range("2025-01-01", periods=n)
    close = np.array([path_fn(i) for i in range(n)], dtype=float)
    return pd.DataFrame({"open": close, "high": close, "low": close, "close": close, "volume": 1e6}, index=idx)


def test_fast_regime_flags_risk_off_on_sharp_drop():
    up = lambda i: 100 + 0.2 * i                                   # noqa: E731
    drop = lambda i: 100 + 0.2 * i if i < 252 else 150.4 - 2.0 * (i - 251)   # noqa: E731
    hb_drop = lambda i: 100 + 0.3 * i if i < 252 else 175.6 - 6.0 * (i - 251)  # noqa: E731
    syms = {"market": "SPY", "growth": "QQQ", "high_beta": "SPHB", "fear": "VIXY"}
    vix = _bars(lambda i: 15.0 if i < 255 else 20.0)
    calm = compute_regime({"SPY": _bars(up), "QQQ": _bars(up), "SPHB": _bars(up), "VIXY": _bars(lambda i: 18.0 - 0.01 * i)},
                          syms, {"bull": 1.2, "neutral": 1.0, "bear": 0.6}, {"fast": True})
    sell = compute_regime({"SPY": _bars(drop), "QQQ": _bars(drop), "SPHB": _bars(hb_drop), "VIXY": vix},
                          syms, {"bull": 1.2, "neutral": 1.0, "bear": 0.6}, {"fast": True})
    slow = compute_regime({"SPY": _bars(drop), "QQQ": _bars(drop), "SPHB": _bars(hb_drop), "VIXY": vix},
                          syms, {"bull": 1.2, "neutral": 1.0, "bear": 0.6}, {"fast": False})
    assert calm["regime"] == "bull" and not calm["risk_off"]
    assert sell["risk_off"] and sell["regime"] == "bear" and sell["points"] < slow["points"]


def test_bounce_holds_fixed_basket_and_covers_shorts():
    settings = load_settings("B")
    member = get_member("B")
    scores = {s: {"composite": (-0.5 if s in ("AMD", "ANET", "SNOW") else 0.4),
                  "raw": {"close": 100.0, "atr14": 4.0, "ret20_pct": 1.0}} for s in member["symbols"]}
    pos = [{"symbol": "EXPD", "qty": 30.0, "current_price": 100.0, "market_value": 3000.0, "unrealized_plpc": 0.01,
            "avg_entry_price": 99.0}]
    plan = build_order_plan(member=member, settings=settings, run_id="T", scores=scores,
                            decisions=[{"symbol": s, "action": "SELL" if s == "AMD" else "HOLD", "conviction": 0.5, "reason": ""}
                                       for s in member["symbols"]],
                            prices={s: 100.0 for s in member["symbols"]}, positions=pos,
                            account={"equity": 100000.0, "cash": 97000.0},
                            regime={"regime": "bear", "size_multiplier": 0.6, "risk_off": True}, earnings={}, sentiment={})
    buys = {o["symbol"]: o for o in plan["orders"] if o["order_kind"] == "bracket"}
    assert set(buys) == {"AMD", "ANET", "NTRA", "SNOW", "SN", "CRL", "RGA"}
    assert buys["AMD"]["qty"] == 150 and buys["SN"]["qty"] == 125      # 15% and 12.5%, no bear cut
    assert buys["AMD"]["stop_loss"] == 96.0                            # 2xATR = 8%, capped at 4%
    assert any(o["symbol"] == "EXPD" and o["order_kind"] == "close" for o in plan["orders"])
    assert not [o for o in plan["orders"] if o["order_kind"] == "short"]
    st = _settings("B")
    b = _fresh_mock("B", st)
    b.submit_bracket_short("SNOW", 10, 999.0, 1.0, "B-T-SNOW-short")
    out = execution.reconcile(b, st, member, "T9")
    assert any(a["symbol"] == "SNOW" and a["action"] == "cover_short" for a in out["actions"])


def test_bounce_trims_overweight_leader():
    settings = load_settings("A")
    member = get_member("A")
    scores = {s: {"composite": 0.2, "raw": {"close": 100.0, "atr14": 2.0, "ret20_pct": 1.0}} for s in member["symbols"]}
    pos = [{"symbol": "TEAM", "qty": 186.0, "current_price": 100.0, "market_value": 18600.0, "unrealized_plpc": 0.05,
            "avg_entry_price": 95.0}]
    plan = build_order_plan(member=member, settings=settings, run_id="T", scores=scores,
                            decisions=[{"symbol": s, "action": "HOLD", "conviction": 0.5, "reason": ""} for s in member["symbols"]],
                            prices={s: 100.0 for s in member["symbols"]}, positions=pos,
                            account={"equity": 100000.0, "cash": 81400.0}, regime={"regime": "neutral", "size_multiplier": 1.0},
                            earnings={}, sentiment={})
    trim = [o for o in plan["orders"] if o["symbol"] == "TEAM" and o["order_kind"] == "trim"]
    assert trim and trim[0]["qty"] == 61                                # 18.6% -> 12.5%
    assert not any(o["symbol"] == "TEAM" and o["order_kind"] == "bracket" for o in plan["orders"])


def test_introspection_flags_and_risk_inputs():
    import shutil
    from datetime import date
    from core import introspection
    from core.records import member_dir, write_csv
    d = member_dir("A")
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True, exist_ok=True)
    F = ["filled_at_et", "member", "symbol", "side", "filled_qty", "filled_avg_price", "filled_value", "order_type",
         "order_class", "client_order_id", "alpaca_order_id", "status"]
    fills = [
        ["2026-10-13T10:00", "A", "HPE", "buy", 100, 60, 6000, "market", "bracket", "x1", "o1", "filled"],
        ["2026-10-14T10:00", "A", "HPE", "sell", 100, 56, 5600, "stop", "bracket", "x2", "o2", "filled"],
        ["2026-10-15T10:00", "A", "HPE", "buy", 100, 57, 5700, "market", "bracket", "x3", "o3", "filled"],
        ["2026-10-22T10:00", "A", "HPE", "sell", 100, 54, 5400, "stop", "bracket", "x4", "o4", "filled"],
        ["2026-10-20T10:00", "A", "PLTR", "buy", 10, 200, 2000, "market", "bracket", "x5", "o5", "filled"],
        ["2026-10-22T10:00", "A", "PLTR", "sell", 10, 190, 1900, "stop", "bracket", "x6", "o6", "filled"],
    ]
    write_csv(d / "fills.csv", [dict(zip(F, r)) for r in fills], F)
    from core.records import TRADE_FIELDS
    trades = [{"timestamp_et": "2026-10-21T10:00", "symbol": "TEAM", "side": "sell", "action": "TRIM", "est_price": "200",
               "reason": "stretched, trim", "status": "accepted", "mode": "paper"}]
    write_csv(d / "trades.csv", [{k: t.get(k, "") for k in TRADE_FIELDS} for t in trades], TRADE_FIELDS)
    member = get_member("A")
    pos = [{"symbol": "TEAM", "qty": 50, "unrealized_plpc": 0.05}]
    ev = introspection.build_evidence(member, load_settings("A"), {"TEAM": 210.0}, pos, today=date(2026, 10, 26))
    rf = ev["rule_flags"]
    assert rf["avoid"] == ["HPE"] and "PLTR" in rf["caution"] and rf["hold"] == ["TEAM"]
    assert "HPE" in introspection.evidence_table(ev)
    final = introspection.merge_flags(ev, {"caution_symbols": ["msft", "ZZZ"], "avoid_symbols": []}, member["symbols"])
    assert final["avoid"] == ["HPE"] and set(final["caution"]) == {"PLTR", "MSFT"}
    introspection.remember("A", "R1", ["l1"], final, "agent+rules")
    assert introspection.load_memory("A")[-1]["lessons"] == ["l1"]
    # the risk tool applies the inputs
    settings = load_settings("A", extra={"strategy": {"mode": "standard"}, "risk": {"max_stop_pct": 0.05, "force_exit_score": -0.30}})
    scores = {s: {"composite": 0.6, "raw": {"close": 100.0, "atr14": 2.0}} for s in member["symbols"]}
    held = [{"symbol": "TEAM", "qty": 50.0, "current_price": 100.0, "market_value": 5000.0, "unrealized_plpc": 0.05,
             "avg_entry_price": 95.0}]
    plan = build_order_plan(member=member, settings=settings, run_id="T", scores=scores,
                            decisions=[{"symbol": "MSFT", "action": "BUY", "conviction": 1.0, "reason": ""},
                                       {"symbol": "TEAM", "action": "SELL", "conviction": 1.0, "reason": "stretched"}],
                            prices={s: 100.0 for s in member["symbols"]}, positions=held,
                            account={"equity": 100000.0, "cash": 95000.0}, regime={"regime": "neutral", "size_multiplier": 1.0},
                            earnings={}, sentiment={}, caution_symbols=final["caution"], hold_symbols=final["hold"])
    o = {x["symbol"]: x for x in plan["orders"]}
    assert o["MSFT"]["qty"] == 37                                       # 7.5% x 1.0 x 0.5 caution
    assert "TEAM" not in o and any("introspection" in s["why"] for s in plan["skipped"])
