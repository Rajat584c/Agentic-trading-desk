"""Web UI (Streamlit). Start with:  streamlit run ui/app.py
Phone access:  ngrok http 8501   (set UI_PASSWORD in .env first)

Tabs: Run | Approvals | Portfolio | Performance | Agent logs | Experiments
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.config import RECORDS_DIR, load_members, load_settings, save_members  # noqa: E402
from core.records import member_dir, read_csv, read_json  # noqa: E402
from core.scoring import ALL_INDICATORS, DIMENSIONS  # noqa: E402

st.set_page_config(page_title="Trading Agents", page_icon="📈", layout="wide")


# ------------------------------------------------------------------ auth
def gate() -> None:
    pwd = os.getenv("UI_PASSWORD")
    if not pwd:
        st.sidebar.warning("UI_PASSWORD is not set in .env. Set it before sharing via ngrok.")
        return
    if st.session_state.get("authed"):
        return
    st.title("Trading Agents")
    entered = st.text_input("Password", type="password")
    if st.button("Log in"):
        if entered == pwd:
            st.session_state["authed"] = True
            st.rerun()
        st.error("Wrong password")
    st.stop()


gate()
members = load_members()

# ------------------------------------------------------------------ sidebar
st.sidebar.title("📈 Trading Agents")
mid = st.sidebar.selectbox("Member", list(members), format_func=lambda m: f"{m}: {members[m].get('name', m)}")
settings = load_settings(mid)
kill = RECORDS_DIR / "KILL"
kill_on = st.sidebar.toggle("Kill switch (stop all trading)", value=kill.exists())
if kill_on and not kill.exists():
    kill.parent.mkdir(parents=True, exist_ok=True)
    kill.write_text("stopped from UI")
elif not kill_on and kill.exists():
    kill.unlink()
st.sidebar.caption(f"Broker mode: **{settings['broker']['mode']}** (paper only) · Experiment: **{settings['experiment_id']}**")
sched = read_json(RECORDS_DIR / "scheduler_status.json", {}) or {}
if sched:
    st.sidebar.caption(f"Scheduler last update: {sched.get('updated_et', '-')}")
    for k, v in sched.items():
        if k.startswith("crew_") or k == "eod":
            st.sidebar.caption(f"{k}: {v.get('last_start_et', '')[11:16]} ET, exit {v.get('exit_code')}")

tabs = st.tabs(["▶️ Run", "✅ Approvals", "💼 Portfolio", "📊 Performance", "🧠 Agent logs", "🧪 Experiments"])


def runs_for(m: str) -> list[Path]:
    d = member_dir(m) / "runs"
    return sorted([p for p in d.iterdir() if p.is_dir()], reverse=True) if d.exists() else []


def table(rows, **kw):
    df = pd.DataFrame(rows)
    if df.empty:
        st.info("Nothing yet.")
    else:
        st.dataframe(df, width="stretch", hide_index=True, **kw)


# ------------------------------------------------------------------ Run
with tabs[0]:
    m = members[mid]
    st.subheader(f"Run the crew for {m.get('name', mid)}")
    c1, c2 = st.columns(2)
    hb = c1.text_input("High beta stocks (S&P 500 High Beta Index)", ", ".join(m["high_beta"]))
    gen = c2.text_input("General stocks", ", ".join(m["general"]))
    hb_list = [s.strip().upper() for s in hb.split(",") if s.strip()]
    gen_list = [s.strip().upper() for s in gen.split(",") if s.strip()]
    total = len(hb_list) + len(gen_list)
    st.caption(f"{total} stocks, {len(hb_list)} high beta ({100 * len(hb_list) / max(total, 1):.0f}%). Guideline: 10-15 stocks, at least 30% high beta.")
    if st.button("💾 Save stock list to config"):
        members[mid]["high_beta"], members[mid]["general"] = hb_list, gen_list
        save_members(members)
        st.success("Saved to config/members.yaml")

    with st.expander("Indicators and weights", expanded=False):
        enabled = st.multiselect("Enabled indicators", ALL_INDICATORS, default=settings["scoring"]["enabled_indicators"],
                                 help=" | ".join(f"{d}: {', '.join(v)}" for d, v in DIMENSIONS.items()))
        cols = st.columns(5)
        weights = {d: cols[i].slider(d, 0.0, 1.0, float(settings["scoring"]["weights"].get(d, 0.2)), 0.05)
                   for i, d in enumerate(DIMENSIONS)}

    with st.expander("Alpaca keys (optional, this run only, never saved)", expanded=False):
        k1, k2 = st.columns(2)
        api_key = k1.text_input("API key", type="password")
        api_secret = k2.text_input("Secret key", type="password")
        st.caption("Leave empty to use this member's keys from .env.")

    o1, o2, o3, o4 = st.columns(4)
    dry = o1.checkbox("Dry run", value=settings["execution"]["dry_run"])
    approval = o2.checkbox("Require approval", value=settings["execution"]["require_approval"])
    force = o3.checkbox("Run if market closed", value=False)
    mock = o4.checkbox("Mock broker", value=settings["broker"]["mode"] == "mock")

    def run_env() -> dict:
        env = {**os.environ}
        if api_key and api_secret:
            env["ALPACA_API_KEY"], env["ALPACA_SECRET_KEY"] = api_key.strip(), api_secret.strip()
        return env

    b1, b2 = st.columns(2)
    if b1.button("🔍 Preview scores (no LLM, no orders)", width="stretch"):
        try:
            os.environ.update({k: v for k, v in run_env().items() if k.startswith("ALPACA_")})
            if mock:
                settings["broker"]["mode"] = "mock"
            from core.broker import get_broker
            from core.scoring import score_universe
            br = get_broker(mid, settings)
            syms = hb_list + gen_list
            with st.spinner("One batched bars request + scoring..."):
                bars = br.get_daily_bars(syms, settings["data"]["lookback_days"])
                sc = score_universe(bars, weights, enabled)
            rows = [{"symbol": s, "type": "High beta" if s in hb_list else "General", "composite": v.get("composite"),
                     **(v.get("dimensions") or {}), "rsi": (v.get("raw") or {}).get("rsi14"),
                     "ret20_%": (v.get("raw") or {}).get("ret20_pct"), "error": v.get("error", "")} for s, v in sc.items()]
            table(sorted(rows, key=lambda r: r["composite"] or -9, reverse=True))
        except Exception as e:  # noqa: BLE001
            st.error(f"Preview failed: {e}")
        finally:
            os.environ.pop("ALPACA_API_KEY", None)
            os.environ.pop("ALPACA_SECRET_KEY", None)

    if b2.button("🚀 Run crew now", type="primary", width="stretch"):
        cmd = [sys.executable, "run_crew.py", "--member", mid, "--symbols", ",".join(hb_list + gen_list),
               "--weights", json.dumps(weights), "--indicators", ",".join(enabled)]
        cmd += ["--dry-run"] if dry else []
        cmd += ["--approval"] if approval else []
        cmd += ["--force"] if force else []
        cmd += ["--mock"] if mock else []
        box = st.empty()
        lines: list[str] = []
        with st.spinner("Crew running (1-4 minutes)..."):
            proc = subprocess.Popen(cmd, cwd=ROOT, env=run_env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            for line in proc.stdout:
                if "warn" in line.lower():
                    continue
                lines.append(line.rstrip())
                box.code("\n".join(lines[-25:]))
            proc.wait()
        latest = runs_for(mid)[0] if runs_for(mid) else None
        man = read_json(latest / "run_manifest.json", {}) if latest else {}
        (st.success if proc.returncode == 0 else st.error)(f"Run {man.get('run_id')}: {man.get('status')}")
        if man.get("plan_status") == "pending_approval":
            st.warning("Orders are waiting in the Approvals tab.")
        plan = read_json(latest / "order_plan.json", {}) if latest else {}
        if plan:
            table([{k: o.get(k) for k in ("symbol", "side", "qty", "order_kind", "est_value", "stop_loss", "take_profit", "status", "reason")}
                   for o in plan.get("orders", [])])

# ------------------------------------------------------------------ Approvals
with tabs[1]:
    from core.execution import approve_pending_plan

    pending = [(r, read_json(r / "order_plan.json", {})) for r in runs_for(mid)]
    pending = [(r, p) for r, p in pending if p and p.get("status") == "pending_approval"]
    if not pending:
        st.info("No orders waiting for approval. Tick 'Require approval' (or set execution.require_approval) to use this.")
    for r, p in pending:
        st.markdown(f"**Run {p['run_id']}** · regime {p.get('regime')} · {p['summary']}")
        table([{k: o.get(k) for k in ("symbol", "side", "qty", "order_kind", "est_price", "est_value", "stop_loss",
                                      "take_profit", "conviction", "reason")} for o in p["orders"]])
        a, b = st.columns(2)
        if a.button("Approve and send", key=f"ok{r.name}", type="primary"):
            st.json(approve_pending_plan(mid, r / "order_plan.json", True))
        if b.button("Reject", key=f"no{r.name}"):
            st.json(approve_pending_plan(mid, r / "order_plan.json", False))

# ------------------------------------------------------------------ Portfolio
with tabs[2]:
    if st.button("🔄 Load live account"):
        try:
            from core.broker import get_broker
            br = get_broker(mid, settings)
            acct, pos = br.get_account(), br.get_positions()
            c = st.columns(4)
            c[0].metric("Equity", f"${acct['equity']:,.0f}", f"{acct['equity'] - acct['last_equity']:+,.0f} today")
            c[1].metric("Cash", f"${acct['cash']:,.0f}")
            c[2].metric("Positions", len(pos))
            c[3].metric("Market", "Open" if br.get_clock()["is_open"] else "Closed")
            table([{**p, "unrealized_plpc": round(100 * p["unrealized_plpc"], 2)} for p in pos])
            st.caption("Open orders (stops, take-profits, pending)")
            table(br.get_open_orders())
        except Exception as e:  # noqa: BLE001
            st.error(f"Could not reach the broker: {e}")

# ------------------------------------------------------------------ Performance
with tabs[3]:
    eq = pd.DataFrame(read_csv(member_dir(mid) / "daily_equity.csv"))
    if not eq.empty:
        for col in ("equity", "cum_pct", "spy_cum_pct", "sphb_cum_pct"):
            eq[col] = pd.to_numeric(eq[col], errors="coerce")
        last = eq.iloc[-1]
        c = st.columns(4)
        c[0].metric("Equity", f"${last['equity']:,.0f}")
        c[1].metric("Return", f"{last['cum_pct']:+.2f}%")
        c[2].metric("SPY", f"{last['spy_cum_pct']:+.2f}%" if pd.notna(last["spy_cum_pct"]) else "-")
        c[3].metric("SPHB", f"{last['sphb_cum_pct']:+.2f}%" if pd.notna(last["sphb_cum_pct"]) else "-")
        st.line_chart(eq.set_index("date")[["cum_pct", "spy_cum_pct", "sphb_cum_pct"]]
                      .rename(columns={"cum_pct": f"Member {mid}", "spy_cum_pct": "SPY", "sphb_cum_pct": "SPHB"}),
                      y_label="Cumulative return (%)")
    else:
        st.info("daily_equity.csv appears after the first EOD job (16:15 ET) or: python -m jobs.eod")
    st.markdown("#### Trades")
    table(list(reversed(read_csv(member_dir(mid) / "trades.csv"))))
    st.markdown("#### Latest decisions")
    dec = read_csv(member_dir(mid) / "decisions.csv")
    if dec:
        last_run = dec[-1]["run_id"]
        table([d for d in dec if d["run_id"] == last_run])
    st.markdown("#### Errors")
    table([e for e in reversed(read_csv(RECORDS_DIR / "errors.csv")) if e.get("member") in (mid, "")][:50])

# ------------------------------------------------------------------ Agent logs
with tabs[4]:
    rs = runs_for(mid)
    if not rs:
        st.info("No runs yet.")
    else:
        run = st.selectbox("Run", rs, format_func=lambda p: f"{p.name}  ·  {read_json(p / 'run_manifest.json', {}).get('status', '')}")
        man = read_json(run / "run_manifest.json", {}) or {}
        st.caption(f"Regime: {man.get('regime')} · LLMs: {man.get('llms')} · fallbacks: {man.get('fallbacks')} · "
                   f"tokens: {(man.get('token_usage') or {}).get('total_tokens') if isinstance(man.get('token_usage'), dict) else '-'}")
        for md in sorted(run.glob("*.md")):
            with st.expander(md.name):
                st.markdown(md.read_text(encoding="utf-8"))
        with st.expander("order_plan.json"):
            st.json(read_json(run / "order_plan.json", {}))

# ------------------------------------------------------------------ Experiments
with tabs[5]:
    exp_rows = read_csv(RECORDS_DIR / "experiments" / "experiments.csv")
    table(exp_rows)
    c1, c2 = st.columns(2)
    with c1.form("start_exp"):
        st.markdown("**Start an experiment**")
        eid = st.text_input("ID", f"E{len(exp_rows) + 1}")
        emem = st.multiselect("Members", list(members), default=list(members))
        etype = st.selectbox("Change type", ["baseline", "llm", "indicators", "architecture", "risk", "prompt", "stocks"])
        change = st.text_input("What changed")
        hyp = st.text_input("Hypothesis")
        if st.form_submit_button("Start") and change and hyp:
            out = subprocess.run([sys.executable, "-m", "jobs.experiments", "start", "--id", eid, "--members", ",".join(emem),
                                  "--type", etype, "--change", change, "--hypothesis", hyp], cwd=ROOT, capture_output=True, text=True)
            st.code(out.stdout + out.stderr)
    with c2.form("close_exp"):
        st.markdown("**Close an experiment**")
        open_ids = [r["exp_id"] for r in exp_rows if r["status"] == "open"]
        cid = st.selectbox("ID", open_ids or ["-"])
        verdict = st.selectbox("Verdict", ["worked", "failed", "mixed", "inconclusive"])
        why = st.text_area("Why (your own explanation)")
        if st.form_submit_button("Close") and open_ids and why:
            out = subprocess.run([sys.executable, "-m", "jobs.experiments", "close", "--id", cid, "--verdict", verdict,
                                  "--why", why], cwd=ROOT, capture_output=True, text=True)
            st.code(out.stdout + out.stderr)
