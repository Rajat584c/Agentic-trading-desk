"""Experiment log (deliverable #4): what you changed, why, and whether it worked.

    # before changing anything
    python -m jobs.experiments start --id E2 --members A,B,C --type indicators \\
        --change "Added market regime filter" --hypothesis "Fewer losing entries in weak markets"

    # when the window ends (metrics are filled in automatically)
    python -m jobs.experiments close --id E2 --verdict worked \\
        --why "Max drawdown fell from -4.1% to -2.3% while return held up"

    python -m jobs.experiments list

Every trade, decision and daily equity row is tagged with the active experiment id.
experiments.md is regenerated on every change, ready to paste into the report.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.config import CONFIG_DIR, RECORDS_DIR, load_members  # noqa: E402
from core.metrics import round_trips, win_rate, window_metrics  # noqa: E402
from core.records import member_dir, now_et, read_csv, read_json, write_csv, write_json  # noqa: E402

EXP_DIR = RECORDS_DIR / "experiments"
CSV = EXP_DIR / "experiments.csv"
FIELDS = ["exp_id", "status", "members", "start_date", "end_date", "change_type", "change", "hypothesis",
          "config_snapshot", "return_pct", "spy_pct", "sphb_pct", "alpha_vs_spy_pct", "sharpe", "max_drawdown_pct",
          "trades", "closed_trades", "win_rate_pct", "llm_fallbacks", "errors", "verdict", "why"]


def _rows():
    return read_csv(CSV)


def _save(rows):
    write_csv(CSV, rows, FIELDS)
    write_markdown(rows)


def write_markdown(rows):
    lines = ["# Experiment log", "",
             "| ID | Members | Window | Change | Hypothesis | Return | vs SPY | Max DD | Win rate | Verdict | Why |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    def v(r, k, unit=""):
        x = r.get(k)
        return "-" if x in (None, "") else f"{x}{unit}"

    for r in rows:
        lines.append(f"| {r['exp_id']} | {r['members']} | {r['start_date']} to {r.get('end_date') or 'open'} | "
                     f"[{r['change_type']}] {r['change']} | {r['hypothesis']} | {v(r, 'return_pct', '%')} | "
                     f"{v(r, 'alpha_vs_spy_pct', ' pp')} | {v(r, 'max_drawdown_pct', '%')} | "
                     f"{v(r, 'win_rate_pct', '%')} | {v(r, 'verdict')} | {v(r, 'why')} |")
    (EXP_DIR / "experiments.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def start(a):
    EXP_DIR.mkdir(parents=True, exist_ok=True)
    rows = _rows()
    if any(r["exp_id"] == a.id for r in rows):
        sys.exit(f"{a.id} already exists")
    members = [m.strip().upper() for m in a.members.split(",")]
    for r in rows:  # an experiment for the same member closes the previous one's window
        if r["status"] == "open" and set(r["members"].split(",")) & set(members):
            sys.exit(f"{r['exp_id']} is still open for {r['members']}. Close it first.")
    snap = EXP_DIR / f"{a.id}_config"
    snap.mkdir(exist_ok=True)
    for f in ("settings.yaml", "members.yaml"):
        shutil.copy(CONFIG_DIR / f, snap / f)
    rows.append({"exp_id": a.id, "status": "open", "members": ",".join(members),
                 "start_date": a.start or str(now_et().date()), "change_type": a.type, "change": a.change,
                 "hypothesis": a.hypothesis, "config_snapshot": str(snap.relative_to(RECORDS_DIR))})
    _save(rows)
    active = read_json(EXP_DIR / "active.json", {}) or {}
    for m in members:
        active[m] = a.id
    write_json(EXP_DIR / "active.json", active)
    print(f"Started {a.id} for {members}. Config snapshot: {snap}")


def _member_stats(m: str, start: str, end: str, exp_id: str) -> dict:
    eq = pd.DataFrame(read_csv(member_dir(m) / "daily_equity.csv"))
    if not eq.empty:
        for c in ("equity", "spy_close", "sphb_close"):
            eq[c] = pd.to_numeric(eq[c], errors="coerce")
    met = window_metrics(eq, start, end) if not eq.empty else {}
    trades = [t for t in read_csv(member_dir(m) / "trades.csv") if t.get("experiment_id") == exp_id]
    fills = [f for f in read_csv(member_dir(m) / "fills.csv") if start <= f["filled_at_et"][:10] <= end]
    trips = round_trips(fills)
    fallbacks = 0
    for mf in (member_dir(m) / "runs").glob("*/run_manifest.json"):
        j = read_json(mf, {}) or {}
        if j.get("experiment_id") == exp_id:
            fallbacks += len(j.get("fallbacks") or [])
    errors = sum(1 for e in read_csv(RECORDS_DIR / "errors.csv") if e.get("member") == m and start <= e["timestamp_et"][:10] <= end)
    return {**met, "trades": len(trades), "trips": trips, "fallbacks": fallbacks, "errors": errors}


def close(a):
    rows = _rows()
    row = next((r for r in rows if r["exp_id"] == a.id), None)
    if not row:
        sys.exit(f"{a.id} not found")
    end = a.end or str(now_et().date())
    stats = [_member_stats(m, row["start_date"], end, a.id) for m in row["members"].split(",")]

    def avg(k):
        vals = [s[k] for s in stats if s.get(k) is not None]
        return round(sum(vals) / len(vals), 2) if vals else ""

    trips = [t for s in stats for t in s["trips"]]
    row.update({"status": "closed", "end_date": end, "return_pct": avg("return_pct"), "spy_pct": avg("spy_pct"),
                "sphb_pct": avg("sphb_pct"), "alpha_vs_spy_pct": avg("alpha_vs_spy_pct"), "sharpe": avg("sharpe"),
                "max_drawdown_pct": avg("max_drawdown_pct"), "trades": sum(s["trades"] for s in stats),
                "closed_trades": len(trips), "win_rate_pct": win_rate(trips) or "",
                "llm_fallbacks": sum(s["fallbacks"] for s in stats), "errors": sum(s["errors"] for s in stats),
                "verdict": a.verdict, "why": a.why})
    _save(rows)
    active = read_json(EXP_DIR / "active.json", {}) or {}
    for m in row["members"].split(","):
        if active.get(m) == a.id:
            active.pop(m)
    write_json(EXP_DIR / "active.json", active)
    print(json.dumps({k: row[k] for k in FIELDS if k not in ("change", "hypothesis", "why")}, indent=1))


def list_(a):
    for r in _rows():
        print(f"{r['exp_id']:5} {r['status']:7} {r['members']:7} {r['start_date']} -> {r.get('end_date') or 'open':10} "
              f"{r['change_type']:13} ret {r.get('return_pct') or '-':>6}%  verdict {r.get('verdict') or '-'}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start")
    s.add_argument("--id", required=True)
    s.add_argument("--members", default=",".join(load_members()))
    s.add_argument("--type", required=True, choices=["llm", "indicators", "architecture", "risk", "prompt", "stocks", "baseline"])
    s.add_argument("--change", required=True)
    s.add_argument("--hypothesis", required=True)
    s.add_argument("--start", help="YYYY-MM-DD (default today)")
    c = sub.add_parser("close")
    c.add_argument("--id", required=True)
    c.add_argument("--verdict", required=True, choices=["worked", "failed", "mixed", "inconclusive"])
    c.add_argument("--why", required=True, help="your own explanation (the part graders read)")
    c.add_argument("--end", help="YYYY-MM-DD (default today)")
    sub.add_parser("list")
    a = ap.parse_args()
    {"start": start, "close": close, "list": list_}[a.cmd](a)


if __name__ == "__main__":
    main()
