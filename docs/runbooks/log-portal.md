# Log Portal & System Monitor (N50)

One place for every log, read by **Admin → System Monitor** and by read-only
access tokens (`/api/ops/*`).

```
logs/
├── system/{backend,worker,nginx,frontend}/YYYYMMDD-HH.jsonl   rolling 12 h (UTC hours)
├── pages/{page}/{psid}/YYYY-MM-DD.jsonl                       today + yesterday (local day)
└── ops/                                                        host helper <-> app files
```

| What | Kept | Notes |
|---|---|---|
| System logs | 12 h | JSON lines; secrets, tokens, PSIDs redacted; query strings never logged |
| Page messages | today + yesterday | only for pages with message logging on; reset at 12 AM |
| Grouped errors (`system_errors`) | 7 days | one row per distinct error, with count |
| Token audit (`ops_access_logs`) | 30 days | every token call |
| Docker console logs | 10 MB x 3 per container | `x-logging` in docker-compose.yml |

**Log budget** = `log_budget_percent` (default 5 %, Admin → System Monitor →
Storage) of the total disk, minimum 200 MB; system logs 30 %, page messages
70 %. Below 15 % free disk the logs shrink first (yesterday's messages →
older system hours → today's oldest messages). Maintenance runs every
10 minutes in the worker (`log_maintenance_task`).

## Request / trace ids

- Every API response has `X-Request-ID`; the same id is on every log line of
  that request and on its grouped error.
- Every webhook message gets a trace id `m-…` in the worker; it is on the
  worker's lines (`[TRACE] received / done / failed`) and on the page's
  message log entries.

## Access tokens

Admin → System Monitor → Access Tokens: create (7/30/90 days, optional
"can read page messages"), regenerate (old one stops at once), revoke. Only
a SHA-256 is stored. Use:

```bash
curl -H "Authorization: Bearer nxops_…" https://api.nuronixis.com/api/ops/report
curl -H "Authorization: Bearer nxops_…" "https://api.nuronixis.com/api/ops/logs?source=all&level=warning&since_minutes=120"
```

Tokens are read-only: they cannot manage tokens, change settings or clean up.
5 failed attempts per 15 min lock the IP (`LOGIN_RATE_LIMIT`).

## Host helper (Docker usage + Clean up button)

The app has no Docker access. `scripts/ops/host_agent.py` runs from the
server user's crontab every minute: it writes Docker disk usage, container
states and the running commits to `logs/ops/host_status.json`, and when the
admin presses **Clean up** it runs a fixed list — `docker builder prune -f`
and `docker image prune -f` (dangling only). It never touches containers,
volumes, media or `.env`.

Install once on the server (as the user that runs docker):

```bash
cd ~/apps/nuronixis-backend && bash scripts/ops/install_host_agent.sh
```

## When the backend itself is down

```bash
bash ~/apps/nuronixis-backend/scripts/ops/report.sh
```

Read-only: container states, resources, Docker disk, last container logs
and the last portal errors.
