"""Pre-flight check. Run this before the first live day:  python scripts/check_setup.py

Checks Python, packages, .env keys, each member's Alpaca paper account (account, clock,
ONE batched bars request, news), Groq models, Ollama models and the MCP server tool list.
Never prints full keys.
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

OK, BAD, WARN = "✅", "❌", "⚠️ "
problems = 0


def line(status, what, detail=""):
    global problems
    if status == BAD:
        problems += 1
    print(f"{status} {what:38} {detail}")


def mask(k):
    return f"{k[:4]}…{k[-3:]}" if k and len(k) > 8 else "(missing)"


def main():
    print(f"\nTrading agents pre-flight  ({datetime.now():%d %b %Y %H:%M})\n")
    v = sys.version_info
    line(OK if (3, 11) <= v[:2] <= (3, 13) else BAD, "Python version", f"{v.major}.{v.minor} (need 3.11-3.13)")
    for pkg in ("crewai", "crewai_tools", "mcp", "alpaca", "apscheduler", "streamlit", "vaderSentiment", "pandas"):
        try:
            __import__(pkg)
            line(OK, f"import {pkg}")
        except Exception as e:  # noqa: BLE001
            line(BAD, f"import {pkg}", str(e)[:80])
    if not (ROOT / ".env").exists():
        line(BAD, ".env file", "copy .env.example to .env and fill it in")

    from core.broker import AlpacaBroker
    from core.config import alpaca_credentials, get_member, load_members, load_settings

    settings = load_settings()
    for m in load_members():
        key, sec = alpaca_credentials(m)
        if not key or not sec:
            line(BAD, f"Alpaca keys member {m}", "missing in .env")
            continue
        try:
            st = load_settings(m)
            b = AlpacaBroker(m, st)
            a = b.get_account()
            c = b.get_clock()
            line(OK, f"Alpaca account member {m}", f"key {mask(key)} · equity ${a['equity']:,.0f} · cash ${a['cash']:,.0f} · "
                 f"market {'OPEN' if c['is_open'] else 'closed'}")
            syms = get_member(m)["symbols"]
            bars = b.get_daily_bars(syms + ["SPY", "SPHB", "VIXY"], settings["data"]["lookback_days"])
            short = [s for s in syms if s not in bars or len(bars[s]) < 210]
            line(OK if not short else WARN, f"Batched bars member {m}",
                 f"{len(bars)} symbols in 1 request" + (f" · short history: {short}" if short else ""))
            news = b.get_news(syms, datetime.now(timezone.utc) - timedelta(hours=48), 50)
            line(OK, f"News member {m}", f"{len(news)} articles in last 48h")
        except Exception as e:  # noqa: BLE001
            line(BAD, f"Alpaca member {m}", str(e)[:120])

    import requests

    from crew.llms import groq_key, ollama_ready, resolve_profile
    profiles = {k: resolve_profile(k, p) for k, p in settings["llm"]["profiles"].items()}
    groq_models = {p["model"] for p in profiles.values() if p["provider"] == "groq"}
    for m in [None] + list(load_members()):
        k = groq_key(m)
        label = f"Groq key {'(shared)' if m is None else 'member ' + m}"
        if not k:
            line(WARN if m else BAD, label, "missing")
            continue
        try:
            r = requests.get("https://api.groq.com/openai/v1/models", headers={"Authorization": f"Bearer {k}"}, timeout=10)
            r.raise_for_status()
            avail = {x["id"] for x in r.json()["data"]}
            missing = groq_models - avail
            line(OK if not missing else BAD, label, f"{mask(k)} · " + ("configured models available" if not missing else
                 f"NOT available: {missing}. Some options: {sorted(a for a in avail if 'llama' in a or 'gpt-oss' in a or 'qwen' in a)[:6]}"))
        except Exception as e:  # noqa: BLE001
            line(BAD, label, str(e)[:100])
    for name, p in profiles.items():
        if p["provider"] == "ollama":
            ok, why = ollama_ready(p["model"])
            line(OK if ok else WARN, f"Ollama profile '{name}'", f"{p['model']}: {why}" + ("" if ok else " (fallback to Groq will be used)"))

    async def mcp_check():
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        params = StdioServerParameters(command=sys.executable, args=["-m", "mcp_server.server"], cwd=str(ROOT),
                                       env={**os.environ, "MEMBER_ID": "A", "RUN_ID": "selftest", "RUN_DIR": "/tmp/mcp_selftest"})
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                return [t.name for t in (await s.list_tools()).tools]
    try:
        names = asyncio.run(mcp_check())
        line(OK, "Local MCP server", f"{len(names)} tools: {', '.join(names)}")
    except Exception as e:  # noqa: BLE001
        line(BAD, "Local MCP server", str(e)[:120])

    print(f"\n{'All good. You are ready to trade.' if problems == 0 else f'{problems} problem(s) to fix above.'}\n")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
