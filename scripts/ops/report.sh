#!/usr/bin/env bash
# Read-only fallback report (N50) for when the backend itself is down and the
# System Monitor API cannot answer. Run on the server over SSH and paste the
# output. Changes nothing.
#
#     bash ~/apps/nuronixis-backend/scripts/ops/report.sh
APP="$(cd "$(dirname "$0")/../.." && pwd)"

echo "== TIME ==";        date -u
echo "== COMMITS ==";     git -C "$APP" log -1 --format='backend  %h %cI %s'; git -C "$APP/../nuronixis-frontend" log -1 --format='frontend %h %cI %s' 2>/dev/null
echo "== CONTAINERS ==";  docker ps -a --filter name=nuronixis --format 'table {{.Names}}\t{{.State}}\t{{.Status}}'
echo "== RESOURCES ==";   uptime; free -h; df -h /
echo "== DOCKER DISK =="; docker system df
for c in nuronixis-backend nuronixis-arq-worker nuronixis-nginx; do
  echo "== LOGS: $c (last 40) =="; docker logs --tail 40 "$c" 2>&1 | tail -40
done
echo "== PORTAL ERRORS (last 3 h, last 40) =="
find "$APP/logs/system" -name '*.jsonl' -mmin -180 2>/dev/null | sort | xargs -r grep -h '"level": "error"' 2>/dev/null | tail -40
echo "== HOST HELPER =="; ls -la "$APP/logs/ops" 2>/dev/null; crontab -l 2>/dev/null | grep nuronixis-host-agent || echo "host helper not installed"
