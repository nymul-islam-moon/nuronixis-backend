# Observability

Where the backend writes logs, how errors are grouped and shown, and how to debug a problem without Docker
access from inside the app.

## 1. Log Portal (`app/core/log_portal.py`)

All application logs are JSON lines on disk under `logs/` (gitignored):

```
logs/
├── system/{backend,worker,nginx,frontend}/YYYYMMDD-HH.jsonl   one file per UTC hour, rolling window
├── pages/{page}/{psid}/YYYY-MM-DD.jsonl                       page message logs (local day)
├── testlab/                                                    Test Lab run logs (gone after 1 hour)
└── ops/                                                        files shared with the host helper
```

- `log_portal.setup("backend")` in `app/main.py`, and the worker's own setup, route Python logging into the portal.
- Files are only appended (`O_APPEND`), never renamed, so API, worker and nginx write side by side.
- Every entry goes through `redact()` first (tokens, keys, password/secret fields, long digit runs such as PSIDs).
- Browser warnings and errors arrive through `POST /api/log/frontend` (rate limited, message clipped to 2000
  chars) and land in `logs/system/frontend/`.
- nginx writes its access/error logs into `logs/system/nginx` (volume in `docker-compose.yml`).

**Retention** (`app/modules/ops/services/log_maintenance.py`): system logs keep a 12-hour window
(`SYSTEM_WINDOW_HOURS`); the log budget is `log_budget_percent` of the disk (default 5 %, minimum 200 MB). Below
15 % free disk, or over the budget, `logs_guard_task` cleans early. Docker console output is capped at 10 MB × 3
per container.

## 2. Request and trace ids

- `RequestContextMiddleware` (`app/core/request_context.py`) gives every API request a short id, returns it as
  `X-Request-ID`, stamps it on each log line (`rid`) and writes one access line (method, path, status, duration).
  The query string is never logged. `/health` is skipped.
- Webhook messages get a trace id `m-…` in the worker, written on the worker's lines and the page message log.

When a user reports an error, ask for the `X-Request-ID` (or the time) and search `logs/system/backend/` for it.

## 3. Grouped errors (`app/modules/ops/services/error_tracker.py`)

The error tracker is the log portal's error sink: every `ERROR` record and `logger.exception` in the API and worker
(including ARQ job failures), plus browser errors, is stored in `system_errors`, grouped by a fingerprint of source
+ error type + code location (numbers and ids are stripped). One bug that fires a thousand times is one row with a
count. Rows are kept 7 days. A new error group can raise a super-admin notification.

## 4. System Monitor (`/api/ops/*`, Console → System Monitor)

Read with the admin login or a QA access token (`app/modules/ops/routers/ops.py`):

| Endpoint | Shows |
|---|---|
| `/api/ops/health` | Per component status `ok` / `warn` / `down` (Postgres, Redis instances, worker, host) |
| `/api/ops/metrics`, `/api/ops/storage` | Host CPU/memory/disk from `/proc`, DB and log sizes, Docker disk from the host helper |
| `/api/ops/workers` | ARQ worker heartbeat, slots (`max_jobs`, busy, free), queue size and the jobs running now |
| `/api/ops/logs` | System log lines, filterable by source, level and time |
| `/api/ops/errors`, `/api/ops/errors/{id}` | Grouped errors with traceback |
| `/api/ops/report` | Everything above in one call |
| `/api/ops/version` | Running commit information |

The super admin also has `/api/admin/ops/*` (tokens, log budget, Clean up) and Console → System → Schedulers
(`/api/admin/schedulers`) with every scheduled job's last run and next due time.

## 5. Notifications

`app/modules/admin/services/notification_service.py`: any part of the system calls `raise_notice(...)` and later
`resolve(...)`. A notice with an open `dedupe_key` is bumped instead of duplicated. Recipients are the super admin,
a manager or a Page owner; panels receive changes live over SSE (`/api/{admin,manager,page}/notifications/stream`,
fed by `integrations/notify_bus.py`). Writers never raise.

## 6. AI API health

`app/modules/admin/services/ai_health_service.py` tracks the active OpenAI key: `not_configured`, `unknown`, `ok`,
`warning` (rate limit, OpenAI down) or `down` (key rejected or out of credit). AI errors are grouped in
`ai_api_errors` and listed in Console → AI API (`GET /api/admin/ai-api/errors`, paged). `openai_client.call_openai`
has a circuit breaker so a slow or failing OpenAI does not block replies.

## 7. Debugging checklist

1. `curl -s http://127.0.0.1:8000/health` on the server; nginx answers 503 with a JSON message when the backend is
   down.
2. Console → System Monitor → Health / Workers / Errors (or `/api/ops/report` with a QA token).
3. Read-only Docker views: `docker ps`, `docker logs --tail 200 nuronixis-backend` (or `nuronixis-arq-worker`).
4. If the backend itself is down: `bash scripts/ops/report.sh` on the server.
5. Webhook delivery: Console webhook events (`GET /admin/webhook/events`); successful records stay 24 h in Redis,
   failed ones are stored in Postgres (`webhook_events`).
