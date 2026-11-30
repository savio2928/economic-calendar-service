#!/bin/bash
# Quick status: launchd state, API health, latest heartbeat.
HOME_DIR="$(cd "$(dirname "$0")/.." && pwd)"
UID_NUM="$(id -u)"
for LABEL in com.guidingstar.economic-calendar com.guidingstar.economic-calendar.watchdog; do
  STATE=$(launchctl print "gui/$UID_NUM/$LABEL" 2>/dev/null | awk -F'= ' '/^\tstate =/{print $2; exit}')
  PID=$(launchctl print "gui/$UID_NUM/$LABEL" 2>/dev/null | awk -F'= ' '/^\tpid =/{print $2; exit}')
  echo "$LABEL: ${STATE:-not loaded} ${PID:+(pid $PID)}"
done
echo "--- API /health"
curl -s --max-time 5 http://127.0.0.1:8765/health || echo "API not responding"
echo
echo "--- heartbeat"
cat "$HOME_DIR/data/health/daemon_heartbeat.json" 2>/dev/null || echo "no heartbeat file"
echo
