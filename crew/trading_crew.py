"""CrewAI side: agents, tasks, prompt tables, PM-output validation and per-agent .md logs."""
from __future__ import annotations

import json
import re
import warnings
from pathlib import Path

import yaml
from crewai import Agent, Crew, Process, Task
from pydantic import BaseModel, Field, ValidationError

from core.records import write_agent_log, write_json
from core.risk import normalise_decisions

HERE = Path(__file__).resolve().parent
warnings.filterwarnings("ignore", message="function callbacks cannot be serialized")

AGENT_KEYS = ["regime_analyst", "technical_analyst", "sentiment_analyst", "introspection_analyst",
              "portfolio_manager", "risk_manager", "execution_trader"]
LOG_NAMES = {  # camelCase names used in the .md file names (agentNameDDMMYYYY-HH:MM.md)
    "regime_analyst": "regimeAnalyst", "technical_analyst": "technicalAnalyst",
    "sentiment_analyst": "sentimentAnalyst", "portfolio_manager": "portfolioManager",
    "risk_manager": "riskManager", "execution_trader": "executionTrader",
    "introspection_analyst": "introspectionAgent",
}
TASK_AGENT = {"regime_task": "regime_analyst", "technical_task": "technical_analyst",
              "sentiment_task": "sentiment_analyst", "portfolio_task": "portfolio_manager",
              "risk_task": "risk_manager", "execution_task": "execution_trader",
              "introspection_task": "introspection_analyst"}


# ------------------------------------------------------------------ PM output schema

class StockDecision(BaseModel):
    symbol: str
    action: str = Field(pattern=r"^(BUY|HOLD|TRIM|SELL)$")
    conviction: float = Field(ge=0, le=1)
    reason: str = ""


class PMDecisions(BaseModel):
    market_view: str = ""
    decisions: list[StockDecision]


def extract_json(text: str) -> dict:
    """Pull the first JSON object out of an LLM answer (handles ```json fences and chatter)."""
    text = re.sub(r"```(?:json)?", "", text or "")
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object found")
    return json.loads(text[start:end + 1])


def parse_pm_output(text: str) -> PMDecisions:
    data = extract_json(text)
    for d in data.get("decisions", []):  # tolerate lower-case actions / string convictions
        if isinstance(d.get("action"), str):
            d["action"] = d["action"].strip().upper()
        try:
            d["conviction"] = max(0.0, min(1.0, float(d.get("conviction", 0.5))))
        except (TypeError, ValueError):
            d["conviction"] = 0.5
    return PMDecisions.model_validate(data)


def pm_json_example(symbols: list[str]) -> str:
    ex = {"market_view": "one sentence",
          "decisions": [{"symbol": symbols[0], "action": "BUY", "conviction": 0.7, "reason": "one sentence"},
                        {"symbol": symbols[1], "action": "HOLD", "conviction": 0.4, "reason": "one sentence"}]}
    return json.dumps(ex) + "  ... and so on for every symbol."


# ------------------------------------------------------------------ prompt tables

def introspection_json_example() -> str:
    return json.dumps({"lessons": ["<lesson tied to a number from the record>"], "avoid_symbols": [],
                       "caution_symbols": [], "hold_symbols": [],
                       "message_to_risk_manager": "<one sentence>"})


def _n(v, d=2, pct=False):
    if v is None:
        return "-"
    try:
        return f"{float(v):.{d}f}{'%' if pct else ''}"
    except (TypeError, ValueError):
        return str(v)


def scores_table(rows: list[dict]) -> str:
    head = "| Symbol | Type | Price | Composite | Trend | Mom | Volume | Volat | Stats | RSI | ADX | Ret20 | Ret60 | NATR | Hint |"
    lines = [head, "|" + "---|" * 15]
    for r in rows:
        if "error" in r:
            lines.append(f"| {r['symbol']} | - | - | n/a ({r['error']}) |" + " - |" * 11)
            continue
        lines.append("| " + " | ".join([
            r["symbol"], "HB" if r["type"] == "high_beta" else "Gen", _n(r["price"]), _n(r["composite"]),
            _n(r.get("trend")), _n(r.get("momentum")), _n(r.get("volume")), _n(r.get("volatility")),
            _n(r.get("statistics")), _n(r["rsi"], 0), _n(r["adx"], 0), _n(r.get("ret20_pct"), 1, True),
            _n(r.get("ret60_pct"), 1, True), _n(r.get("natr_pct"), 1, True), r["hint"]]) + " |")
    return "\n".join(lines)


def news_table(per_symbol: dict) -> str:
    lines = ["| Symbol | Score | Label | Articles | Negative | Top headline |", "|---|---|---|---|---|---|"]
    for s, v in per_symbol.items():
        head = (v.get("top_headline") or "").replace("|", "/")
        lines.append(f"| {s} | {_n(v.get('score'))} | {v.get('label')} | {v.get('articles', 0)} | "
                     f"{v.get('negative_articles', 0)} | {head} |")
    return "\n".join(lines)


def earnings_table(per_symbol: dict) -> str:
    lines = ["| Symbol | Next earnings | Trading days to | cut_size |", "|---|---|---|---|"]
    for s, v in per_symbol.items():
        lines.append(f"| {s} | {v.get('next_earnings') or '-'} | {v.get('trading_days_to', '-')} | {v.get('cut_size')} |")
    return "\n".join(lines)


def positions_table(positions: list[dict]) -> str:
    if not positions:
        return "(no open positions)"
    lines = ["| Symbol | Qty | Avg cost | Price | Value | Weight | Unrealised P&L |", "|---|---|---|---|---|---|---|"]
    for p in positions:
        lines.append(f"| {p['symbol']} | {_n(p['qty'], 0)} | {_n(p['avg_entry_price'])} | {_n(p['current_price'])} | "
                     f"{_n(p['market_value'], 0)} | {_n(p.get('weight_pct'), 1, True)} | {_n(p.get('unrealized_plpc_pct'), 1, True)} |")
    return "\n".join(lines)


def account_summary(acct: dict) -> str:
    eq, cash = acct["equity"], acct["cash"]
    return f"equity ${eq:,.0f}, cash ${cash:,.0f} ({100 * cash / eq:.0f}% of equity)" if eq else str(acct)


def strategy_note(settings: dict, regime: dict) -> str:
    """One paragraph telling the PM how this member's strategy overlay uses its decisions."""
    st = settings.get("strategy") or {}
    mode = st.get("mode", "standard")
    exp = settings.get("experiment_id", "")
    if mode == "rotation":
        return (f"Experiment {exp}: CONCENTRATED ROTATION. After you decide, the risk tool ranks all stocks "
                f"(60% composite, 40% 20-day relative strength) and holds the top {st.get('top_n', 5)} with composite "
                f"of at least {st.get('min_score', 0.15)} at about {100 * st.get('target_weight', 0.18):.0f}% of equity each. "
                "Your SELL (or a news VETO) removes a stock from the rotation; your BUY on a stock outside the top "
                "ranks is ignored. Use SELL for any top-ranked stock you believe will fall, otherwise BUY or HOLD.")
    if mode == "bounce":
        return (f"Experiment {exp}: BOUNCE BASKET for the final sessions. The risk tool holds a fixed list: "
                f"{', '.join(st.get('basket', []))} (stocks that fell hardest on the last crash day but are still "
                f"above their 200-day average) and {', '.join(st.get('leaders', []))} (the strongest holdings). "
                "Other stocks are sold. Your decisions are logged for the record, but the list is fixed; "
                "give your honest view of each stock.")
    if mode == "long_short":
        live = "IS" if regime.get("risk_off") or regime.get("regime") == "bear" else "is NOT"
        return (f"Experiment {exp}: LONG/SHORT. The market {live} risk-off right now. When risk-off, the risk tool "
                f"also SHORTS up to {st.get('max_shorts', 3)} of the weakest stocks (composite at or below "
                f"{st.get('short_entry_score', -0.30)} and falling over 20 days) and covers them when they recover. "
                "Do not BUY weak, falling stocks; HOLD them so they can be shorted. Your BUY on a stock that is "
                "currently short makes the tool cover it.")
    return (f"Experiment {exp}: STANDARD long-only. Only the strongest names, a stock bought today cannot be sold "
            "today (and vice versa), stops are at most 5% away and trail upward automatically.")


# ------------------------------------------------------------------ crew

def _yaml(name: str) -> dict:
    return yaml.safe_load((HERE / name).read_text(encoding="utf-8"))


class CrewRun:
    """Holds per-run context so task callbacks can write logs and the PM decisions file."""

    def __init__(self, member: dict, settings: dict, run_id: str, run_path: Path, llm_labels: dict):
        self.member, self.settings, self.run_id, self.run_path = member, settings, run_id, run_path
        self.llm_labels = llm_labels
        self.sep = settings.get("logging", {}).get("filename_time_sep", ":")
        self.logs: list[str] = []
        self.pm_issues: list[str] = []

    def log(self, agent_key: str, title: str, body: str, extra: dict | None = None) -> None:
        meta = {"Member": self.member["name"], "Run": self.run_id,
                "Experiment": self.settings.get("experiment_id"), "LLM": self.llm_labels.get(agent_key, "-")}
        meta.update(extra or {})
        p = write_agent_log(self.run_path, LOG_NAMES.get(agent_key, agent_key), title, body, meta, self.sep)
        self.logs.append(p.name)

    def save_pm_decisions(self, decisions: list[dict], market_view: str, decided_by: str) -> None:
        norm, issues = normalise_decisions(decisions, self.member["symbols"])
        self.pm_issues = issues
        write_json(self.run_path / "pm_decisions.json",
                   {"decided_by": decided_by, "market_view": market_view, "decisions": norm, "issues": issues})

    def save_introspection(self, raw: str) -> dict:
        """Merge the agent's lessons with the rule flags, save them for the risk tool and the memory file."""
        from core import introspection
        from core.records import read_json

        path = self.run_path / "introspection.json"
        saved = read_json(path) or {}
        ev = saved.get("evidence")
        if not ev:
            return {"Introspection": "no evidence file (get_trade_lessons not called)"}
        try:
            agent = extract_json(raw)
        except ValueError as e:
            agent = {}
            note = f"agent output not JSON ({str(e)[:80]}); rule flags only"
        else:
            note = "agent lessons merged with rule flags"
        final = introspection.merge_flags(ev, agent, self.member["symbols"])
        lessons = [str(x)[:300] for x in (agent.get("lessons") or ev.get("rule_lessons") or [])][:5]
        write_json(path, {"source": "agent+rules" if agent else "rules", "evidence": ev, "agent": agent,
                          "lessons": lessons, "final": final,
                          "message_to_risk_manager": str(agent.get("message_to_risk_manager", ""))[:400]})
        keep = int((self.settings.get("introspection") or {}).get("memory_keep", 15))
        introspection.remember(self.member["id"], self.run_id, lessons, final, "agent+rules" if agent else "rules", keep)
        return {"Introspection": note, "Avoid": ", ".join(final["avoid"]) or "-",
                "Caution": ", ".join(final["caution"]) or "-", "Hold": ", ".join(final["hold"]) or "-"}

    def callback(self, task_key: str):
        agent_key = TASK_AGENT[task_key]

        def _cb(output):
            raw = getattr(output, "raw", str(output))
            extra = {}
            if task_key == "introspection_task":
                extra.update(self.save_introspection(raw))
            if task_key == "portfolio_task":
                try:
                    pm = parse_pm_output(raw)
                    self.save_pm_decisions([d.model_dump() for d in pm.decisions], pm.market_view, "portfolio_manager_agent")
                    extra["Decisions"] = ", ".join(f"{d.symbol}:{d.action}" for d in pm.decisions)
                except (ValueError, ValidationError) as e:
                    extra["Parse error"] = str(e)[:200]
            self.log(agent_key, f"{output.agent if hasattr(output, 'agent') else agent_key} - {task_key}", raw, extra)
        return _cb


def pm_guardrail(output):  # returns (bool, Any); no annotation on purpose (CrewAI checks it strictly)
    """Reject PM answers that are not valid JSON decisions; CrewAI then asks the PM to retry."""
    try:
        parse_pm_output(output.raw)
        return True, output.raw
    except (ValueError, ValidationError) as e:
        return False, (f"Your answer was not valid. Error: {str(e)[:300]}. Return ONLY one JSON object with "
                       f"'market_view' and 'decisions' (symbol, action BUY/HOLD/TRIM/SELL, conviction 0-1, reason).")


def build_crew(run: CrewRun, llms: dict, tools: dict) -> Crew:
    agents_cfg, tasks_cfg = _yaml("agents.yaml"), _yaml("tasks.yaml")
    st = run.settings
    analyst_tools = {
        "regime_analyst": ["get_market_regime"],
        "technical_analyst": ["get_indicator_detail"],
        "sentiment_analyst": ["get_news_sentiment"],
    } if st["crew"].get("analyst_tools") else {}
    agent_tools = {**analyst_tools, "risk_manager": ["build_order_plan"],
                   "execution_trader": ["submit_orders", "ensure_stop_losses"]}

    agents = {}
    for key in AGENT_KEYS:
        cfg = agents_cfg[key]
        agents[key] = Agent(
            role=cfg["role"], goal=cfg["goal"], backstory=cfg["backstory"], llm=llms[key],
            tools=[tools[t] for t in agent_tools.get(key, []) if t in tools],
            allow_delegation=False, verbose=st["crew"].get("verbose", False),
            max_iter=6 if key in ("risk_manager", "execution_trader") else 3, max_retry_limit=2,
        )

    parallel = st["crew"].get("analysts_parallel", True)
    t = {}
    for key in ("regime_task", "technical_task", "sentiment_task", "introspection_task"):
        c = tasks_cfg[key]
        t[key] = Task(description=c["description"], expected_output=c["expected_output"],
                      agent=agents[TASK_AGENT[key]], async_execution=parallel, callback=run.callback(key))
    c = tasks_cfg["portfolio_task"]
    t["portfolio_task"] = Task(description=c["description"], expected_output=c["expected_output"],
                               agent=agents["portfolio_manager"],
                               context=[t["regime_task"], t["technical_task"], t["sentiment_task"]],
                               guardrail=pm_guardrail, guardrail_max_retries=2, callback=run.callback("portfolio_task"))
    c = tasks_cfg["risk_task"]
    t["risk_task"] = Task(description=c["description"], expected_output=c["expected_output"],
                          agent=agents["risk_manager"],
                          context=[t["portfolio_task"], t["introspection_task"], t["technical_task"], t["sentiment_task"]],
                          callback=run.callback("risk_task"))
    c = tasks_cfg["execution_task"]
    t["execution_task"] = Task(description=c["description"], expected_output=c["expected_output"],
                               agent=agents["execution_trader"], context=[t["risk_task"]],
                               callback=run.callback("execution_task"))

    return Crew(
        agents=list(agents.values()), tasks=list(t.values()), process=Process.sequential,
        max_rpm=st["llm"].get("max_rpm"), memory=False, verbose=st["crew"].get("verbose", False),
        planning=st["crew"].get("planning", False), planning_llm=llms["portfolio_manager"],
    )
