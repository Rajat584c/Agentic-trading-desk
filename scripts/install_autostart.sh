#!/usr/bin/env bash
# One-time: make the whole system run by itself on macOS until you uninstall it.
#
#   bash scripts/install_autostart.sh
#
# Installs 3 launchd agents (start at login, restart automatically if they crash):
#   com.tradingagents.scheduler  crew runs 3x/day + EOD, wrapped in caffeinate (Mac stays awake)
#   com.tradingagents.ui         Streamlit web UI on http://localhost:8501
#   com.tradingagents.ngrok      phone URL (only if NGROK_DOMAIN is set in .env)
# Plus: Ollama as a background service, and a daily wake-up at 19:00 IST in case the Mac sleeps.
#
# Stop everything:  bash scripts/uninstall_autostart.sh
# Check status:     bash scripts/status.sh
set -e
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
PY="$ROOT/.venv/bin/python"
AGENTS="$HOME/Library/LaunchAgents"
LOGS="$ROOT/records/logs"
UID_NUM="$(id -u)"

[ -x "$PY" ] || { echo "Run scripts/setup_mac.sh first (.venv missing)."; exit 1; }
[ -f .env ] || { echo ".env missing. Copy .env.example to .env and fill it in."; exit 1; }
mkdir -p "$AGENTS" "$LOGS"

# read one value from .env without executing it
envval() { grep -E "^$1=" .env | tail -1 | cut -d= -f2- | tr -d '"' | tr -d "'"; }

echo "1/5 Pre-flight check"
"$PY" scripts/check_setup.py || { echo; read -r -p "Problems found above. Install anyway? [y/N] " a; [ "$a" = "y" ] || exit 1; }

echo "2/5 Ollama as a background service"
if command -v brew >/dev/null && brew list ollama >/dev/null 2>&1; then
  brew services start ollama >/dev/null 2>&1 || brew services restart ollama >/dev/null 2>&1 || true
else
  echo "   Ollama not installed with Homebrew: analysts will use Groq."
fi

write_agent() {  # label, then the command as separate arguments
  local label="$1"; shift
  local plist="$AGENTS/$label.plist"
  {
    echo '<?xml version="1.0" encoding="UTF-8"?>'
    echo '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
    echo '<plist version="1.0"><dict>'
    echo "  <key>Label</key><string>$label</string>"
    echo '  <key>ProgramArguments</key><array>'
    for a in "$@"; do echo "    <string>$a</string>"; done
    echo '  </array>'
    echo "  <key>WorkingDirectory</key><string>$ROOT</string>"
    echo '  <key>EnvironmentVariables</key><dict>'
    echo "    <key>PATH</key><string>$ROOT/.venv/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>"
    echo '    <key>PYTHONUNBUFFERED</key><string>1</string>'
    echo '  </dict>'
    echo '  <key>RunAtLoad</key><true/>'
    echo '  <key>KeepAlive</key><true/>'
    echo '  <key>ThrottleInterval</key><integer>30</integer>'
    echo "  <key>StandardOutPath</key><string>$LOGS/$label.out.log</string>"
    echo "  <key>StandardErrorPath</key><string>$LOGS/$label.err.log</string>"
    echo '</dict></plist>'
  } > "$plist"
  plutil -lint "$plist" >/dev/null
  launchctl bootout "gui/$UID_NUM/$label" 2>/dev/null || true
  # bootout is asynchronous: wait until the old copy is gone, then start (retry a few times)
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    launchctl print "gui/$UID_NUM/$label" >/dev/null 2>&1 || break
    sleep 1
  done
  local ok=0
  for _ in 1 2 3 4 5; do
    if launchctl bootstrap "gui/$UID_NUM" "$plist" 2>/dev/null; then ok=1; break; fi
    sleep 2
  done
  if [ "$ok" = 1 ]; then echo "   started $label"
  else launchctl kickstart -k "gui/$UID_NUM/$label" 2>/dev/null && echo "   restarted $label" || echo "   WARNING: could not start $label"; fi
}

echo "3/5 Scheduler and web UI"
# caffeinate -i: no idle sleep, -s: no system sleep on charger. Held only while the scheduler runs.
write_agent com.tradingagents.scheduler /usr/bin/caffeinate -is "$PY" -m jobs.scheduler
write_agent com.tradingagents.ui "$ROOT/.venv/bin/streamlit" run ui/app.py --server.headless true --server.port 8501

echo "4/5 Phone access (ngrok)"
DOMAIN="$(envval NGROK_DOMAIN)"
NGROK_BIN="$(command -v ngrok || true)"
if [ -n "$DOMAIN" ] && [ -n "$NGROK_BIN" ]; then
  if [ -z "$(envval UI_PASSWORD)" ]; then
    echo "   UI_PASSWORD is empty in .env: refusing to expose the UI publicly. Set it and re-run."
  else
    if "$NGROK_BIN" http --help 2>&1 | grep -q -- "--url"; then FLAG="--url=$DOMAIN"; else FLAG="--domain=$DOMAIN"; fi
    write_agent com.tradingagents.ngrok "$NGROK_BIN" http "$FLAG" 8501 --log=stdout
    echo "   phone URL: https://$DOMAIN"
  fi
else
  echo "   skipped (set NGROK_DOMAIN in .env and install ngrok to enable)"
fi

echo "5/5 Daily wake-up (needs your Mac password once)"
# 19:00 IST is before the first run in both US time zones (19:30 IST now, 20:30 IST after 1 Nov).
if sudo pmset repeat wakeorpoweron MTWRF 19:00:00; then
  echo "   Mac will wake at 19:00 Mon-Fri if it is asleep"
else
  echo "   skipped (you can run it later: sudo pmset repeat wakeorpoweron MTWRF 19:00:00)"
fi

echo
echo "Done. Everything now starts by itself at login and restarts if it crashes."
echo "Keep the Mac on the charger with the lid OPEN (the screen may turn off)."
echo "Status: bash scripts/status.sh   ·   Stop: bash scripts/uninstall_autostart.sh"
"$PY" -m jobs.scheduler --show
