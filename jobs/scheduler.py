"""Scheduler: runs every member's crew 3x per trading day plus the EOD job, in New York time.

    python -m jobs.scheduler            # run forever (keep the Mac awake: scripts/start_mac.sh)
    python -m jobs.scheduler --show     # print the schedule in ET and IST, then exit
    python -m jobs.scheduler --now      # run one slot for all members immediately, then exit

Each crew run is a separate subprocess with a timeout, so one failure never stops the others.
Weekends are skipped by the cron rule; US market holidays are skipped by run_crew.py
(it asks Alpaca's clock and exits with status skipped_market_closed).
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.config import RECORDS_DIR, load_settings  # noqa: E402
from core.records import ET, IST, now_et, read_json, write_json  # noqa: E402

LOG_DIR = RECORDS_DIR / "logs"
STATUS = RECORDS_DIR / "scheduler_status.json"


def _status(key: str, value: dict) -> None:
    st = read_json(STATUS, {}) or {}
    st[key] = value
    st["updated_et"] = now_et().isoformat(timespec="seconds")
    write_json(STATUS, st)


def _run(cmd: list[str], name: str, timeout_min: int) -> int:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log = LOG_DIR / f"{now_et():%Y%m%d}_{name}.log"
    started = now_et()
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(f"\n===== {started.isoformat(timespec='seconds')} {' '.join(cmd)}\n")
        fh.flush()
        try:
            code = subprocess.run(cmd, cwd=ROOT, stdout=fh, stderr=subprocess.STDOUT, timeout=timeout_min * 60).returncode
        except subprocess.TimeoutExpired:
            code = -9
            fh.write(f"!!! timed out after {timeout_min} min\n")
    _status(name, {"last_start_et": started.isoformat(timespec="seconds"), "exit_code": code, "log": str(log)})
    return code


def notify(title: str, message: str, priority: str = "default") -> None:
    """Push a phone notification through ntfy.sh (free, no account). Set NTFY_TOPIC in .env and
    subscribe to the same topic in the ntfy app. Silent no-op if not configured."""
    topic = os.getenv("NTFY_TOPIC")
    if not topic:
        return
    try:
        import requests
        requests.post(f"https://ntfy.sh/{topic}", data=message.encode("utf-8"), timeout=10,
                      headers={"Title": title.encode("ascii", "ignore").decode(), "Priority": priority})
    except Exception:  # noqa: BLE001  notifications must never break trading
        pass


def _latest_manifest(member: str) -> dict:
    from core.records import member_dir
    runs = sorted((member_dir(member) / "runs").glob("*/run_manifest.json"))
    return (read_json(runs[-1], {}) or {}) if runs else {}


def crew_job(member: str, timeout_min: int):
    code = _run([sys.executable, "run_crew.py", "--member", member], f"crew_{member}", timeout_min)
    m = _latest_manifest(member)
    status = m.get("status", f"exit {code}")
    if status == "skipped_market_closed":
        return code
    s = m.get("plan_summary") or {}
    shorts = f" / {s.get('shorts', 0)} shorts / {s.get('covers', 0)} covers" if s.get("shorts") or s.get("covers") else ""
    msg = (f"{status} · {m.get('strategy', '')} · regime {m.get('regime', '-')}{' RISK-OFF' if m.get('risk_off') else ''}"
           f" · {s.get('buys', 0)} buys / {s.get('sells', 0)} sells{shorts}"
           f" · plan {m.get('plan_status', '-')}")
    if m.get("fallbacks"):
        msg += f" · fallbacks: {', '.join(m['fallbacks'])}"
    bad = code != 0 or not status.startswith("ok")
    notify(f"Member {member} run {m.get('run_id', '')}", msg, "high" if bad else "low")
    return code


def eod_job():
    code = _run([sys.executable, "-m", "jobs.eod"], "eod", 10)
    from core.records import member_dir, read_csv
    parts, spy = [], None
    for mbr in load_settings()["schedule"]["member_order"]:
        rows = read_csv(member_dir(mbr) / "daily_equity.csv")
        if rows:
            r = rows[-1]
            parts.append(f"{mbr}: {float(r['cum_pct']):+.2f}%")
            spy = r.get("spy_cum_pct")
    if parts:
        notify("EOD P&L", " · ".join(parts) + (f" · SPY {float(spy):+.2f}%" if spy not in (None, "") else ""))
    elif code != 0:
        notify("EOD job failed", f"exit {code}, see records/logs", "high")
    return code


def heartbeat():
    """Runs every minute. On macOS the scheduler's internal timer pauses while the Mac sleeps,
    so a long wait (e.g. overnight until 10:00 ET) ends hours late. Waking every minute makes the
    scheduler re-check the wall clock, so missed slots fire within ~1 minute of the Mac waking."""
    _status("heartbeat", {"last_start_et": now_et().isoformat(timespec="seconds")})


def build(sched: BlockingScheduler, settings: dict) -> list[tuple[str, str]]:
    sc = settings["schedule"]
    plan = []
    sched.add_job(heartbeat, "interval", seconds=60, id="heartbeat", coalesce=True,
                  misfire_grace_time=None, max_instances=1)
    for slot in sc["slots_et"]:
        h, m = map(int, slot.split(":"))
        for i, member in enumerate(sc["member_order"]):
            t = datetime(2000, 1, 1, h, m) + timedelta(minutes=i * sc["member_offset_minutes"])
            sched.add_job(crew_job, CronTrigger(day_of_week="mon-fri", hour=t.hour, minute=t.minute, timezone=ET),
                          args=[member, sc["run_timeout_minutes"]], id=f"crew_{member}_{t:%H%M}",
                          misfire_grace_time=7200, coalesce=True, max_instances=1)
            plan.append((f"{t:%H:%M}", f"crew {member}"))
    h, m = map(int, sc["eod_et"].split(":"))
    sched.add_job(eod_job, CronTrigger(day_of_week="mon-fri", hour=h, minute=m, timezone=ET), id="eod",
                  misfire_grace_time=3600, coalesce=True)
    plan.append((sc["eod_et"], "EOD records"))
    return plan


def show(plan):
    today = now_et().date()
    print("Schedule (Mon-Fri). IST shown for today's date; it shifts by 1 hour when US daylight saving changes.")
    for t, what in plan:
        h, m = map(int, t.split(":"))
        et = datetime(today.year, today.month, today.day, h, m, tzinfo=ET)
        print(f"  {t} ET  =  {et.astimezone(IST):%H:%M} IST   {what}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--now", action="store_true", help="run one slot for all members now")
    args = ap.parse_args()
    settings = load_settings()
    sched = BlockingScheduler(timezone=ET)
    plan = build(sched, settings)
    if args.show:
        show(plan)
        return
    if args.now:
        for mbr in settings["schedule"]["member_order"]:
            print(mbr, "exit", crew_job(mbr, settings["schedule"]["run_timeout_minutes"]))
        return
    show(plan)
    _status("scheduler", {"started_et": now_et().isoformat(timespec="seconds"), "jobs": len(plan)})
    notify("Trading scheduler started", f"{len(plan)} jobs scheduled, Mon-Fri, New York time", "low")
    print("Scheduler running. Ctrl+C to stop. Logs:", LOG_DIR)
    try:
        sched.start()
    except (KeyboardInterrupt, SystemExit):
        pass


if __name__ == "__main__":
    main()
