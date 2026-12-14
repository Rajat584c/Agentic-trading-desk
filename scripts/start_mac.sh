#!/usr/bin/env bash
# Start everything for a trading day on macOS and keep the Mac awake.
#   bash scripts/start_mac.sh          scheduler + web UI
#   bash scripts/start_mac.sh --ngrok  also expose the UI to your phone (set UI_PASSWORD first)
# Stop with Ctrl+C (stops all three).
set -e
cd "$(dirname "$0")/.."
source .venv/bin/activate
mkdir -p records/logs

(pgrep -x ollama >/dev/null) || (ollama serve > records/logs/ollama.log 2>&1 &)

# caffeinate -i keeps the Mac from idle-sleeping while the scheduler runs.
# Keep the lid OPEN and the charger plugged in (closing the lid still sleeps most MacBooks).
caffeinate -i python -m jobs.scheduler > records/logs/scheduler.out 2>&1 &
SCHED=$!
streamlit run ui/app.py --server.headless true --server.port 8501 > records/logs/ui.out 2>&1 &
UI=$!
trap 'kill $SCHED $UI ${NGROK:-} 2>/dev/null; echo stopped' INT TERM

echo "Scheduler PID $SCHED  ·  UI http://localhost:8501  ·  logs in records/logs/"
python -m jobs.scheduler --show

if [ "$1" == "--ngrok" ]; then
  ngrok http 8501 --log=stdout > records/logs/ngrok.log 2>&1 &
  NGROK=$!
  sleep 4
  echo "Phone URL: $(curl -s localhost:4040/api/tunnels | python -c 'import sys,json;print(json.load(sys.stdin)["tunnels"][0]["public_url"])')"
fi
wait $SCHED
