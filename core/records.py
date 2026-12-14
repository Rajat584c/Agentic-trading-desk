"""Everything that writes to disk lives here, so all deliverables share one layout.

records/
  KILL                                  <- create this file to stop all trading
  errors.csv                            <- every error from every member
  experiments/experiments.csv, active.json, experiments.md
  member_A/
    trades.csv          orders sent (or simulated) with the reasoning behind them
    fills.csv           fills reconciled by the EOD job
    decisions.csv       every stock, every run: scores, regime, sentiment, action
    daily_equity.csv    EOD equity vs SPY and SPHB
    positions_eod.csv   EOD positions snapshot
    runs/DDMMYYYY-HHMM/
        regimeAnalystDDMMYYYY-HH:MM.md  ... one .md per agent
        market_data.json, pm_decisions.json, order_plan.json, run_manifest.json
"""
from __future__ import annotations

import csv
import json
import os
import traceback
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from core.config import RECORDS_DIR

ET = ZoneInfo("America/New_York")
IST = ZoneInfo("Asia/Kolkata")

TRADE_FIELDS = [
    "timestamp_et", "timestamp_ist", "run_id", "member", "experiment_id", "symbol", "side", "qty",
    "order_type", "limit_price", "stop_loss", "take_profit", "est_price", "est_value",
    "composite_score", "regime", "sentiment", "action", "conviction", "reason",
    "client_order_id", "alpaca_order_id", "status", "mode",
]
DECISION_FIELDS = [
    "timestamp_et", "run_id", "member", "experiment_id", "symbol", "stock_type", "price",
    "composite", "trend", "momentum", "volume", "volatility", "statistics", "signal_hint",
    "regime", "sentiment_score", "sentiment_label", "days_to_earnings", "held_qty",
    "action", "conviction", "decided_by", "reason",
]
ERROR_FIELDS = ["timestamp_et", "member", "run_id", "where", "error", "detail"]
FILL_FIELDS = [
    "filled_at_et", "member", "symbol", "side", "filled_qty", "filled_avg_price", "filled_value",
    "order_type", "order_class", "client_order_id", "alpaca_order_id", "status",
]


def now_et() -> datetime:
    return datetime.now(ET)


def member_dir(member_id: str) -> Path:
    p = RECORDS_DIR / f"member_{member_id.upper()}"
    p.mkdir(parents=True, exist_ok=True)
    return p


def new_run_id(ts: datetime | None = None) -> str:
    return (ts or now_et()).strftime("%d%m%Y-%H%M")


def run_dir(member_id: str, run_id: str) -> Path:
    p = member_dir(member_id) / "runs" / run_id
    p.mkdir(parents=True, exist_ok=True)
    return p


def append_csv(path: Path, row: dict, fields: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in fields})


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fields})


def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def log_error(member: str | None, where: str, error: Exception | str, run_id: str | None = None) -> None:
    detail = traceback.format_exc() if isinstance(error, Exception) else ""
    if detail.strip() == "NoneType: None":
        detail = ""
    append_csv(
        RECORDS_DIR / "errors.csv",
        {
            "timestamp_et": now_et().isoformat(timespec="seconds"),
            "member": member or "",
            "run_id": run_id or os.getenv("RUN_ID", ""),
            "where": where,
            "error": str(error)[:500],
            "detail": detail[-1500:],
        },
        ERROR_FIELDS,
    )


def agent_log_name(agent_key: str, ts: datetime, sep: str = ":") -> str:
    """technicalAnalyst + 12/10/2026 10:05 -> technicalAnalyst12102026-10:05.md"""
    return f"{agent_key}{ts.strftime('%d%m%Y')}-{ts.strftime('%H')}{sep}{ts.strftime('%M')}.md"


def write_agent_log(folder: Path, agent_key: str, title: str, body: str, meta: dict, sep: str = ":") -> Path:
    ts = now_et()
    path = folder / agent_log_name(agent_key, ts, sep)
    lines = [f"# {title}", ""]
    for k, v in meta.items():
        lines.append(f"- **{k}**: {v}")
    lines += ["", "---", "", body.strip(), ""]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def kill_switch_on() -> bool:
    return (RECORDS_DIR / "KILL").exists()
