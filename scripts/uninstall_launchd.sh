#!/bin/bash
# Stop and remove both LaunchAgents. Data and logs are kept. Idempotent.
set -uo pipefail
UID_NUM="$(id -u)"
for LABEL in com.guidingstar.economic-calendar.watchdog com.guidingstar.economic-calendar; do
  launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null && echo "stopped $LABEL" || echo "$LABEL not loaded"
  rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
done
