#!/usr/bin/env bash
# Pull-based deploy. The server runs only what the `production` branch holds.
#
# Run it from cron on the server, for example every 5 minutes:
#   */5 * * * * cd ~/apps/nuronixis-backend && ./scripts/deploy_production.sh >> ~/deploy-nuronixis-backend.log 2>&1
#
# It does nothing when production has no new commit. Otherwise it fast-forwards the checkout, rebuilds with
# docker compose, checks HEALTH_URL, and goes back to the previous commit if the check fails.
# Settings (environment): HEALTH_URL (default http://localhost:8000/health), HEALTH_WAIT_SECONDS (default 90).
set -euo pipefail

cd "$(cd "$(dirname "$0")/.." && pwd)"
HEALTH_URL="${HEALTH_URL:-http://localhost:8000/health}"
HEALTH_WAIT_SECONDS="${HEALTH_WAIT_SECONDS:-90}"
LOG_FILE="${DEPLOY_LOG:-deploy.log}"
log() { echo "$(date -Is) $*" | tee -a "$LOG_FILE"; }

# one run at a time
exec 9>"/tmp/nuronixis-deploy-$(basename "$PWD").lock"
flock -n 9 || exit 0

git fetch -q origin production
before="$(git rev-parse HEAD)"
target="$(git rev-parse origin/production)"
[ "$before" = "$target" ] && exit 0
# a commit that already failed its health check is not tried again until a newer one arrives
if [ -f .deploy_failed_commit ] && [ "$(cat .deploy_failed_commit)" = "$target" ]; then exit 0; fi

log "new commit on production: ${before:0:7} -> ${target:0:7}"
git checkout -q production
git pull -q --ff-only origin production || { log "FAILED: cannot fast-forward (local changes?). Nothing changed."; exit 1; }

healthy() {
  local waited=0
  while [ "$waited" -lt "$HEALTH_WAIT_SECONDS" ]; do
    if curl -fsS -m 5 -o /dev/null "$HEALTH_URL"; then return 0; fi
    sleep 5; waited=$((waited + 5))
  done
  return 1
}

docker compose up -d --build
if healthy; then
  rm -f .deploy_failed_commit
  log "deployed ${target:0:7}"
else
  log "FAILED health check at $HEALTH_URL; going back to ${before:0:7}"
  git checkout -q "$before"
  docker compose up -d --build
  healthy && log "restored ${before:0:7}" || log "STILL UNHEALTHY after restoring ${before:0:7}: check the server"
  echo "$target" > .deploy_failed_commit
  git checkout -q production
  git reset -q --hard "$before"    # the checkout stays on the last working commit until a newer one lands
  exit 1
fi
