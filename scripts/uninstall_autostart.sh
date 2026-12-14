#!/usr/bin/env bash
# Stop and remove everything install_autostart.sh set up. Records and config are kept.
#   bash scripts/uninstall_autostart.sh            stop all
#   bash scripts/uninstall_autostart.sh --pause    stop now; everything starts again at next login/restart
cd "$(dirname "$0")/.."
UID_NUM="$(id -u)"
for label in com.tradingagents.scheduler com.tradingagents.ui com.tradingagents.ngrok; do
  launchctl bootout "gui/$UID_NUM/$label" 2>/dev/null && echo "stopped $label"
  [ "$1" = "--pause" ] || rm -f "$HOME/Library/LaunchAgents/$label.plist"
done
if [ "$1" != "--pause" ]; then
  sudo pmset repeat cancel && echo "daily wake-up removed"
fi
echo "Ollama is still running as a service (brew services stop ollama to stop it)."
