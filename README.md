# Agentic Trading Desk

A team of seven AI agents that traded three US stock accounts on its own for 11 trading days, built with **CrewAI**, a custom **MCP server** and the **Alpaca paper trading API**.

Each account started with $100,000 of paper money and a fixed list of 12 stocks. The crew ran three times every trading day from 13 to 27 October 2026, placed 195 orders and saved the reasoning of every agent on every run. All three accounts finished in profit while the S&P 500 fell.

> Built as the final group project for the PGDM (Big Data Analytics) programme at FORE School of Management, New Delhi. Paper trading only, never real money.

![Cumulative return of the three accounts against SPY and the high-beta index](docs/images/cum_return.png)

## Results

| Account | Start | Value on 27 Oct | Return | vs S&P 500 (SPY) |
|---|---|---|---|---|
| Member A | $100,000 | $101,304 | +1.30% | +2.37 pts |
| Member B | $100,000 | $101,651 | +1.65% | +2.72 pts |
| Member C | $100,000 | $100,584 | +0.58% | +1.66 pts |
| **Group** | **$300,000** | **$303,539** | **+1.18%** | **+2.25 pts** |
| SPY | | | -1.07% | |
| S&P 500 High Beta (SPHB) | | | -5.65% | |

To be upfront about where the gain came from: most of it sits in positions still open on 27 October, valued at that day's close. Closed trades lost money, mostly in the first week, when 14 of our 36 stocks (all technology) fell about 10% straight after the lists were locked. The project is as much about diagnosing that loss and fixing the system live as it is about the final number.

Full trade history, daily P&L, every agent log and the experiment log are in [`results/`](results/).

## How it works

![Architecture](docs/images/architecture.png)

The agents never talk to the broker. Every price they read and every order they place goes through our own MCP server (`mcp_server/server.py`), which holds the API keys and the risk rules. The CrewAI crew is the MCP client and starts the server as a subprocess over stdio for each run.

![What happens in one run](docs/images/one_run.png)

| Agent | Job | Model |
|---|---|---|
| Regime Analyst | Reads SPY, QQQ, SPHB and VIXY and judges whether the market favours risk today | llama3.1 8B (local, Ollama) |
| Technical Analyst | Ranks the 12 stocks on the indicator scores and flags overheated ones | llama3.1 8B (local) |
| News Analyst | Scores recent headlines and flags earnings reports due soon | llama3.1 8B (local) |
| Introspection Agent | Reads our own trade history and writes lessons for the Risk Manager | gpt-oss-120b (Groq) |
| Portfolio Manager | Decides BUY, HOLD, TRIM or SELL for each stock, as structured JSON | gpt-oss-120b (Groq) |
| Risk Manager | Vetoes unsafe buys, applies the lessons, calls the order-sizing tool | gpt-oss-120b (Groq) |
| Execution Trader | Sends the approved plan and checks every holding has a stop-loss | gpt-oss-20b (Groq) |

The three analysts and the Introspection Agent run in parallel, so a full run takes two to four minutes.

**MCP tools (13):** `reconcile_positions`, `get_bars_batch`, `compute_scores`, `get_indicator_detail`, `get_market_regime`, `get_news_sentiment`, `get_earnings_flags`, `get_account_and_positions`, `get_trade_lessons`, `build_order_plan`, `submit_orders`, `ensure_stop_losses`, `get_portfolio_history`.

### Design decisions

- **LLMs judge, code does the maths.** Indicators, scores, position sizes and stop levels are computed in Python. The Portfolio Manager only picks an action per stock. `build_order_plan` turns that into exact orders and saves them, and `submit_orders` will only send a plan whose ID matches, so a model can never place an order the risk code has not checked.
- **Risk rules live below the agents** (`core/risk.py`): bracket orders with a stop at most 5% below entry that trails up, 15% cap per stock, 2% cash floor, forced exit at -8%, no same-day buy and sell, half size before earnings. No prompt can change them.
- **One data call per run.** `get_bars_batch` fetches 420 days of daily bars for all 12 stocks plus four index ETFs in a single request. The heavy data stays inside the server and agents get compact tables, which keeps free-tier token use low.
- **Right-sized models.** Summarising runs on a free local 8B model. Decisions go to a 120B model. Each member uses a separate Groq key and runs start five minutes apart to stay inside free-tier limits.
- **It degrades gracefully.** If an LLM call fails, the run falls back to a rule-based plan built from the same scores and logs it. Every tool returns JSON and never raises. In 84 live runs the fallback was never needed.
- **Paper only, enforced in code.** The config loader refuses `paper: false`, and keys stay in `.env` inside the server process.

### Stock scoring

Each run scores every stock from -1 to +1 using 15 indicators in five groups: trend 25%, momentum 25%, statistics 20%, volume 15% and volatility 15%. A market filter labels the day bull, neutral or bear, and the label sets position size and the score needed to buy. From the second experiment the filter also checks the last five days, so it reacts to a sell-off within days rather than weeks.

![Indicator weights](docs/images/weights.png)

### Introspection Agent

Added after faculty feedback on our interim report. Before each decision a tool reads the member's full trade record and the group's experiment results. Fixed rules flag each stock as **AVOID** (two or more losing trades and $300+ lost: no new money), **CAUTION** (a recent stop-out or losing record: half-size buys) or **HOLD** (a winner we kept selling too early: the Portfolio Manager cannot sell it). The agent can add stocks to any list but can never remove a rule flag. Its lessons are saved to `introspection_memory.json`, so each run builds on the last.

![Learning loop](docs/images/learning_loop.png)

## Experiments

We changed one set of things at a time and logged a hypothesis before each change. The full log, with the config used for each run, is in [`results/experiments/`](results/experiments/).

| Exp. | Dates | Change | Result | Verdict |
|---|---|---|---|---|
| E1 | 13 to 16 Oct | Baseline: score-based picks, LLM portfolio manager, wide ATR stops | Group -1.8%, SPY -1.9% | Mixed: slow market filter, wide stops, churn and a stop-order bug |
| E2a | 19 to 22 Oct, A | Hold the 5 strongest stocks at about 18% each | +1.5% | Worked |
| E2b | 19 to 22 Oct, B | Short the weakest stocks when the market turns down | +0.6% | Mixed: shorts lost $138 on a tech bounce |
| E2c | 19 to 22 Oct, C | Control: shared fixes only (fast filter, 5% trailing stops, no same-day flips) | -0.3% | Failed: half the money sat idle |
| E3 | 23 to 27 Oct, all | Buy the 4 hardest-hit stocks from the 22 Oct sell-off, keep the 3 strongest | A +1.9%, B +3.5%, C +1.8% | Worked |

E3 was checked against history before going live: on the 13 days since June when the high-beta index fell 2.5% or more, the four worst fallers in each list gained 1.8% to 3.0% on average over the next three days.

![Experiment results](docs/images/experiments.png)

## Tech stack

Python 3.12 · CrewAI 1.15 · MCP (FastMCP, stdio) · alpaca-py · Groq (gpt-oss-120b, gpt-oss-20b) · Ollama (llama3.1 8B) · pandas / numpy · vaderSentiment · Streamlit · ngrok · APScheduler and macOS launchd · ntfy · Docker · pytest

## Try it without any keys

The offline demo runs the whole pipeline with a mock broker and a fake LLM server that answers like each agent:

```bash
git clone https://github.com/<your-username>/<repo-name>.git
cd <repo-name>
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m pytest -q              # 24 tests, no keys needed
bash scripts/offline_demo.sh     # full run for members A, B and C
```

Records are written to `/tmp/trading_demo_records`, including one markdown log per agent per run.

## Run it on your own paper accounts

1. Copy `.env.example` to `.env` and add Alpaca **paper** keys and a Groq key. Never commit `.env`.
2. Install Ollama and run `ollama pull llama3.1:8b`.
3. Check the setup: `python scripts/check_setup.py`
4. A run that plans without sending orders: `python run_crew.py --member A --dry-run --force`
5. The dashboard: `streamlit run ui/app.py` (set `UI_PASSWORD` in `.env` first)

Scheduling, phone access, Docker, configuration and troubleshooting are covered in [`docs/OPERATIONS.md`](docs/OPERATIONS.md).

## Project structure

```
├── run_crew.py            # one crew run for one member (MCP client)
├── mcp_server/server.py   # local MCP server: 13 tools, keys and risk rules live here
├── crew/
│   ├── agents.yaml        # agent roles, goals and backstories
│   ├── tasks.yaml         # task instructions and output formats
│   ├── trading_crew.py    # builds the crew, parallel analysts, logging
│   └── llms.py            # model profiles (Groq, Ollama, fallbacks)
├── core/
│   ├── indicators.py      # 15 technical indicators
│   ├── scoring.py         # weighted composite score
│   ├── market.py          # market regime filter, news sentiment
│   ├── risk.py            # order sizing and hard risk rules
│   ├── execution.py       # orders, trailing stops, reconcile
│   ├── introspection.py   # trade-history evidence and memory
│   ├── broker.py          # Alpaca wrapper plus a mock broker
│   └── metrics.py, records.py, config.py
├── jobs/                  # scheduler, end-of-day job, experiment log CLI
├── ui/app.py              # Streamlit dashboard
├── config/                # settings.yaml, members.yaml, earnings.csv
├── scripts/               # setup, autostart, status, offline demo
├── tests/                 # unit tests, fake LLM server
├── docker/, docker-compose.yml
├── docs/                  # images, operations guide, stock research sheet
└── results/               # archived records from the live trading window
```

## What I would do next

- Backtest the indicator weights on several years of data. They were set by judgement because 11 days is too short to fit them.
- Cap any one sector at about 30% of an account. A single sector decided our first week.
- Run the Introspection Agent from day one instead of the last two days.
- Trade for the full 20 days to get a more reliable read on the strategies.

## Team

Built by Rajat Kumar Jena (Member A) with Ditsya Banerjee (Member B) and Bhargavi Bhat (Member C).

## License and disclaimer

MIT, see [LICENSE](LICENSE). This is an academic project that traded paper money only. Nothing here is financial advice.
