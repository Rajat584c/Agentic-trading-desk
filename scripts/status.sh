#!/usr/bin/env bash
# Quick health check of the unattended setup.   bash scripts/status.sh
cd "$(dirname "$0")/.."
UID_NUM="$(id -u)"
echo "Services"
for label in com.tradingagents.scheduler com.tradingagents.ui com.tradingagents.ngrok; do
  if launchctl print "gui/$UID_NUM/$label" >/dev/null 2>&1; then
    state=$(launchctl print "gui/$UID_NUM/$label" | awk -F'= ' '/state =/{print $2; exit}')
    echo "  ✅ $label ($state)"
  else
    echo "  ⏹  $label (not installed)"
  fi
done
pgrep -x ollama >/dev/null && echo "  ✅ ollama" || echo "  ⚠️  ollama not running (analysts fall back to Groq)"
[ -f records/KILL ] && echo "  🛑 KILL switch is ON (rm records/KILL to resume trading)"
echo
echo "Keep-awake assertion:"
pmset -g assertions 2>/dev/null | grep -i caffeinate | head -2 || echo "  none"
echo
echo "Scheduled wake: $(pmset -g sched 2>/dev/null | grep -i wake | head -1)"
echo
echo "Last runs (records/scheduler_status.json):"
.venv/bin/python - << 'EOF'
import json, pathlib
p = pathlib.Path("records/scheduler_status.json")
if not p.exists():
    print("  no runs yet")
else:
    st = json.loads(p.read_text())
    for k, v in sorted(st.items()):
        if isinstance(v, dict):
            print(f"  {k:12} {v.get('last_start_et', v.get('started_et', ''))}  exit={v.get('exit_code', '-')}")
    from datetime import datetime, timezone
    hb = (st.get("heartbeat") or {}).get("last_start_et")
    if not hb:
        print("  ❌ no heartbeat: scheduler is running old code, restart it")
    else:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(hb)).total_seconds() / 60
        print(f"  {'✅' if age < 3 else '❌'} heartbeat {age:.0f} min ago" + ("" if age < 3 else "  -> scheduler is stuck, restart it"))
EOF
echo
echo "Today's schedule:"
.venv/bin/python -m jobs.scheduler --show | tail -n +2
