#!/usr/bin/env bash
# Install the Nuronixis host helper (N50) into the CURRENT user's crontab.
# Run once on the server, as the user that runs docker (not root):
#
#     bash scripts/ops/install_host_agent.sh
#
# Safe to run again — the cron line is only added once. Remove with:
#     crontab -l | grep -v nuronixis-host-agent | crontab -
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$(cd "$DIR/../.." && pwd)"
AGENT="$DIR/host_agent.py"
PY="$(command -v python3 || true)"
LINE="* * * * * $PY $AGENT >/dev/null 2>&1 # nuronixis-host-agent"

[ -n "$PY" ] || { echo "ERROR: python3 not found."; exit 1; }
command -v crontab >/dev/null || { echo "ERROR: crontab not found (install the 'cron' package)."; exit 1; }
docker ps >/dev/null 2>&1 || { echo "ERROR: this user cannot run docker — run as the server user that runs docker."; exit 1; }
[ -d "$APP_DIR/logs/ops" ] || { echo "ERROR: $APP_DIR/logs/ops does not exist yet — start the backend first (docker compose up -d), then run this again."; exit 1; }

# `crontab -l` exits 1 when the user has no crontab yet, and grep -v exits 1
# when nothing is left — neither is an error here.
EXISTING="$(crontab -l 2>/dev/null || true)"
KEEP="$(printf '%s\n' "$EXISTING" | grep -v "nuronixis-host-agent" || true)"
if [ -n "$KEEP" ]; then
  printf '%s\n%s\n' "$KEEP" "$LINE" | crontab -
else
  printf '%s\n' "$LINE" | crontab -
fi

echo "Cron line installed:"
crontab -l | grep "nuronixis-host-agent"

if "$PY" "$AGENT"; then
  echo "First run OK — $APP_DIR/logs/ops/host_status.json written."
else
  echo "ERROR: first run of the host helper failed (see the message above)."
  exit 1
fi
