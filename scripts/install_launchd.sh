#!/bin/bash
# Install (or re-install) the two per-user LaunchAgents. Idempotent. No sudo.
set -euo pipefail
HOME_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PY="$HOME_DIR/.venv/bin/python"
AGENTS="$HOME/Library/LaunchAgents"
UID_NUM="$(id -u)"
[ -x "$PY" ] || { echo "missing $PY - create the venv first (see README)"; exit 1; }
"$PY" -c "import econ_calendar" || { echo "econ_calendar not installed in venv"; exit 1; }
mkdir -p "$AGENTS" "$HOME_DIR/logs" "$HOME_DIR/data/health"
"$PY" -m econ_calendar.cli --home "$HOME_DIR" init-db
for LABEL in com.guidingstar.economic-calendar com.guidingstar.economic-calendar.watchdog; do
  SRC="$HOME_DIR/launchd/$LABEL.plist"
  DST="$AGENTS/$LABEL.plist"
  sed -e "s#__HOME__#$HOME_DIR#g" -e "s#__PYTHON__#$PY#g" "$SRC" > "$DST.tmp"
  plutil -lint "$DST.tmp" >/dev/null
  if launchctl print "gui/$UID_NUM/$LABEL" >/dev/null 2>&1; then
    launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
    sleep 1
  fi
  mv "$DST.tmp" "$DST"
  launchctl bootstrap "gui/$UID_NUM" "$DST"
  launchctl enable "gui/$UID_NUM/$LABEL"
  echo "installed $LABEL -> $DST"
done
sleep 3
"$HOME_DIR/scripts/status.sh"
