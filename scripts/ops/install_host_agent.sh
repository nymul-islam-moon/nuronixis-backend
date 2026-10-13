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
AGENT="$DIR/host_agent.py"
PY="$(command -v python3)"
LINE="* * * * * $PY $AGENT >/dev/null 2>&1 # nuronixis-host-agent"

docker ps >/dev/null 2>&1 || { echo "This user cannot run docker — run as the server user that runs docker."; exit 1; }

( crontab -l 2>/dev/null | grep -v "nuronixis-host-agent" ; echo "$LINE" ) | crontab -
echo "Cron line installed:"
crontab -l | grep nuronixis-host-agent

"$PY" "$AGENT" && echo "First run OK — logs/ops/host_status.json written."
