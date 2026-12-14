# Results: live trading window, 13 to 27 October 2026

This folder is an archive of what the system recorded while it traded three Alpaca paper accounts. It covers the project window only. When the code runs, it writes new records to `records/`, which git ignores.

| Path | What it holds |
|---|---|
| `member_X/daily_equity.csv` | Account value each day, cumulative return, SPY and SPHB returns, alpha, active experiment |
| `member_X/trades.csv` | Every order the system sent, with the run, reason, score and planned stop |
| `member_X/fills.csv` | Every fill reported by Alpaca |
| `member_X/decisions.csv` | Each stock's score, signal and the Portfolio Manager's action on every run |
| `member_X/positions_eod.csv` | Holdings at each day's close |
| `member_X/introspection_memory.json` | Lessons the Introspection Agent saved between runs |
| `member_X/runs/<DDMMYYYY-HHMM>/` | One folder per run: one markdown log per agent, the market data snapshot, the Portfolio Manager's JSON, the order plan and a run manifest |
| `experiments/` | Experiment log (`experiments.md`, `experiments.csv`) and the exact config used for each experiment |
| `group_daily.csv` | Combined value of the three accounts against SPY and SPHB |
| `errors.csv` | Every error logged during the window (none stopped a run) |
| `errors_13oct_stopbug.csv` | Errors from the 13 October stop-loss bug, kept separately while it was being fixed |

Notes:

- 84 run folders have a `run_manifest.json` with status `ok`: these are the completed live runs. The other 9 folders are runs that stopped part way, on 16 October and on 26 October (the day the Introspection Agent was deployed). They are kept for completeness.
- Agent logs were saved as `agentNameDDMMYYYY-HH:MM.md`, as the course required. In this archive the colon is replaced with a dash so the repository can be cloned on Windows.
- The 27 October values in the CSVs come from the final end-of-day data, which differ by up to 0.06 percentage points from the figures written into the experiment log on the night the project ended.
- Local file paths were removed from the error logs. No API keys or account numbers appear anywhere in this folder.
