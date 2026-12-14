# Operations guide

How to set up, schedule and run the system on a Mac, plus configuration and troubleshooting. For the project overview see the [README](../README.md).

## Setup on a Mac (one time, about 20 minutes)

1. Open Terminal in the project folder and run:
   ```bash
   bash scripts/setup_mac.sh
   ```
   It installs Python 3.12, Ollama and ngrok with Homebrew, creates `.venv`, installs packages, pulls `llama3.1:8b` and runs the unit tests.
2. Copy `.env.example` to `.env` and fill in:
   - one Alpaca **paper** key pair per member (app.alpaca.markets, switch to Paper, generate keys)
   - Groq keys from console.groq.com. One key per member (`GROQ_API_KEY_A/B/C`) is best, since the free tier caps tokens per day per account.
   - `UI_PASSWORD`
3. Check everything:
   ```bash
   source .venv/bin/activate
   python scripts/check_setup.py
   ```
   It tests each Alpaca account, one batched bars call, news, your Groq models, Ollama and the MCP server.
4. First run without sending orders:
   ```bash
   python run_crew.py --member A --dry-run --force
   ```
   Open `records/member_A/runs/<latest>/` and read the seven `.md` files.

No keys yet? `bash scripts/offline_demo.sh` runs the whole pipeline with a mock broker and a fake LLM.

## Running unattended

```bash
bash scripts/install_autostart.sh
```

This installs macOS launchd services that start at login and restart if they crash:

| Service | What it does |
|---|---|
| `com.tradingagents.scheduler` | crew runs 3 times a day plus the end-of-day job, wrapped in `caffeinate` so the Mac does not idle-sleep |
| `com.tradingagents.ui` | dashboard on http://localhost:8501 |
| `com.tradingagents.ngrok` | fixed phone URL (only if `NGROK_DOMAIN` is set) |
| Ollama | Homebrew background service |
| Daily wake | `pmset` wakes the Mac before the first run if it went to sleep |

Optional `.env` values:
- `NGROK_DOMAIN`: a free static domain from dashboard.ngrok.com, so the phone link stays the same after restarts.
- `NTFY_TOPIC`: subscribe to a hard-to-guess topic in the free ntfy app to get a push after every run and a daily P&L.

| Task | Command |
|---|---|
| Check health | `bash scripts/status.sh` |
| Stop trading, keep services running | kill switch in the UI, or `touch records/KILL` |
| Stop until next login | `bash scripts/uninstall_autostart.sh --pause` |
| Remove completely | `bash scripts/uninstall_autostart.sh` |
| Apply code or `.env` changes | run `install_autostart.sh` again |

Keep the Mac on the charger with the lid open. Closing the lid sleeps a MacBook regardless of software settings.

Manual mode for testing: `bash scripts/start_mac.sh --ngrok` runs the same services in the foreground until Ctrl+C.

### Schedule (Mon to Fri, New York time)

| ET | Job |
|---|---|
| 10:00 / 10:05 / 10:10 | Crews A, B, C |
| 12:30 / 12:35 / 12:40 | Crews A, B, C |
| 15:30 / 15:35 / 15:40 | Crews A, B, C |
| 16:15 | End of day: P&L, fills, benchmarks |

`python -m jobs.scheduler --show` prints the mapping in local time. US market holidays are skipped. A run missed while the Mac was asleep still fires within the grace window after waking.

## Phone access

1. Create a free ngrok account, run `ngrok config add-authtoken <token>` and claim a free static domain.
2. Set `UI_PASSWORD` and `NGROK_DOMAIN` in `.env`. The installer refuses to expose the UI without a password.
3. Open `https://<your-domain>` on your phone.

## Experiment log

Log a change before making it, then close it with your own explanation:

```bash
python -m jobs.experiments start --id E1 --type baseline \
  --change "Baseline: 15-indicator composite, LLM portfolio manager" \
  --hypothesis "Momentum leaders beat SPY over 3 days"

python -m jobs.experiments close --id E1 --verdict worked --why "What moved the result and why"
```

Return, alpha vs SPY, Sharpe, drawdown, win rate, trades, fallbacks and errors are filled in automatically, and a copy of the active config is saved with each experiment.

Changes that need only config:

| Experiment | How |
|---|---|
| Different decision model | `.env`: `LLM_DECISION=groq:openai/gpt-oss-120b` |
| Analysts on Groq instead of Ollama | `settings.yaml`: `llm.agents.*_analyst: decision` |
| Different weights | `scoring.weights` |
| Drop indicators | edit `enabled_indicators` |
| Stop distance | `risk.max_stop_pct`, `risk.trailing` |
| Human approval | `execution.require_approval: true`, then approve in the UI |
| Two configs side by side | `members.yaml`: put the change in one member's `overrides` |

## Dashboard

`streamlit run ui/app.py`

- **Run:** edit the stock list, pick indicators and weights, optionally type Alpaca keys for one run (never saved), choose dry run, approval or mock mode, preview scores without an LLM or run the crew
- **Approvals:** approve or reject parked orders
- **Portfolio:** equity, cash, positions, open stop orders
- **Performance:** equity vs SPY and SPHB, trades, decisions, errors
- **Agent logs:** every run's agent files and order plan
- **Experiments:** start and close experiments

## Docker

```bash
cp .env.example .env    # fill it in
ollama serve &          # on the host, if you use Ollama
docker compose up -d --build
docker compose logs -f scheduler
```

The UI is on http://localhost:8501. `records/` and `config/` are mounted, so nothing is lost on restart.

## Configuration

- `config/members.yaml`: stock lists, key variable names, per-member overrides
- `config/settings.yaml`: weights, thresholds, risk, schedule, models, with comments
- `config/earnings.csv`: upcoming earnings dates
- `crew/agents.yaml`, `crew/tasks.yaml`: agent roles and prompts

Agent log filenames follow the course format `agentNameDDMMYYYY-HH:MM.md`. Colons are not valid in Windows filenames, so set `logging.filename_time_sep: "-"` in `settings.yaml` if logs must open on Windows.

## Commands

| Command | What it does |
|---|---|
| `python run_crew.py --member A` | one live run (skips outside market hours) |
| `... --dry-run` / `--approval` / `--force` / `--mock` | plan only / wait for UI approval / ignore market hours / offline simulator |
| `python -m jobs.scheduler [--show/--now]` | run the schedule / print it / run one slot now |
| `python -m jobs.eod` | end-of-day records for all members |
| `python -m jobs.experiments start/close/list` | experiment log |
| `python scripts/check_setup.py` | pre-flight check |
| `python -m pytest -q` | unit tests, no keys needed |

## Troubleshooting

| Symptom | Fix |
|---|---|
| `skipped_market_closed` | expected outside 9:30 to 16:00 ET; add `--force` to test |
| `skipped_kill_switch` | `records/KILL` exists; delete it to resume |
| Groq 429 or rate limit | separate Groq key per member, or a smaller model via `LLM_DECISION` |
| Groq says model not found | `check_setup.py` lists the models your key can use |
| Analysts slow or failing | `ollama pull llama3.1:8b`; if Ollama is down the analysts fall back to Groq |
| `ok_with_fallbacks` | see `fallbacks` and `crew_error` in `run_manifest.json`, and `records/errors.csv` |

## Safety

Paper trading only: `TradingClient(paper=True)` is hard-coded and the config loader refuses `paper: false`. Keys stay in `.env`, which git ignores, and inside the MCP server process. They are never sent to an LLM.
