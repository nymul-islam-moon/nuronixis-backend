# Deployment

How the backend is built, configured, released and updated. AI agents never run state-changing Docker commands;
the commands below are for the person operating the server.

## 1. Containers (`docker-compose.yml`)

| Service | Image | Notes |
|---|---|---|
| `backend` | built from `Dockerfile` (`python:3.12.16-slim`, deps installed with `uv` from `requirements.txt`) | `uvicorn app.main:app --proxy-headers --forwarded-allow-ips=*`, port `${BACKEND_BIND_ADDR:-127.0.0.1}:8000` |
| `arq-worker` | same image | `arq app.worker_settings.WorkerSettings`; scale with `--scale arq-worker=N` |
| `postgres` | `pgvector/pgvector:0.8.7-pg16` | `127.0.0.1:55432`, volume `nuronixis_postgres_data`, DB `nuronixisdb` |
| `redis` | `redis:7.4.12-alpine` | AOF on, volume `nuronixis_redis_data` (ARQ queue must not lose keys) |
| `redis-chat` | `redis:7.4.12-alpine` | no persistence, 256 MB, `allkeys-lru` |
| `redis-cache` | `redis:7-alpine` | no persistence, 256 MB, `allkeys-lru` |
| `nginx` | `nginx:1.31.10` | ports 80/443, `nginx/default.conf`, Cloudflare origin cert from `/etc/ssl/cloudflare/` on the host |

- All services join the external-named network `nuronixis-network`; the frontend's compose file joins it so nginx
  can proxy `nuronixis.com` to the `frontend` container and `api.nuronixis.com` to `backend:8000`.
- Code is bind-mounted (`.:/app`), and `./media` holds uploads, the site logo and page photos.
- Container console logs are capped at 10 MB × 3 files (`x-logging`); the real logs are under `logs/`
  (see [observability.md](observability.md)).
- When the backend is down, nginx answers 503 with the JSON envelope ("Nuronixis is restarting for an update").

## 2. Environment variables

Set in `.env` (never committed). Names only; read them in `app/core/settings.py` and the files listed.

| Group | Variables |
|---|---|
| Database / Redis | `DATABASE_URL` (**required**), `POSTGRES_PASSWORD` (**required**; compose refuses to run without it; must match the password in `DATABASE_URL`; Postgres applies it only when the data volume is first created), `REDIS_URL`, `CHAT_REDIS_URL`, `LIST_CACHE_URL`, `LIST_CACHE_ENABLED`, `LIST_CACHE_TTL_SECONDS` |
| Auth | `SECRET_KEY` (**required**, 32+ random characters; generate with `python -c "import secrets; print(secrets.token_urlsafe(48))"`), `ALGORITHM`, `ACCESS_TOKEN_EXPIRE_MINUTES`, `REFRESH_TOKEN_EXPIRE_DAYS`, `ADMIN_EMAIL`, `ADMIN_PASSWORD`, `ADMIN_NAME`, `TURNSTILE_SECRET_KEY` |
| Encryption | `META_CREDENTIALS_KEY` (Fernet key; see [security.md](security.md#6-secrets)) |
| Meta | `META_APP_ID`, `META_APP_SECRET`, `META_WEBHOOK_VERIFY_TOKEN`, `META_GRAPH_API_VERSION`, `META_LOGIN_CONFIG_ID`, `META_OAUTH_REDIRECT_URI` |
| Google | `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`, `GOOGLE_OAUTH_REDIRECT_URI` |
| URLs / CORS | `FRONTEND_URL`, `CORS_ORIGINS`, `OPS_FRONTEND_URL`, `OPS_NGINX_URL`, `NGROK_URL`, `MEDIA_ROOT` |
| Rate limits | `LOGIN_RATE_LIMIT`, `REFRESH_RATE_LIMIT`, `FRONTEND_LOG_RATE_LIMIT`, `SEARCH_RATE_LIMIT_PER_CUSTOMER`, `SEARCH_RATE_LIMIT_PER_IP`, `OPENAI_LLM_RPM_LIMIT`, `OPENAI_EMBED_RPM_LIMIT` |
| Bot / AI | `BOT_COMBINE_QUIET_SECONDS`, `BOT_DAILY_AI_CAP_USD`, `AI_DECISION_TIMEOUT_S`, `TESTER_DAILY_COST_USD`, `USD_TO_BDT_RATE`, `ENRICHMENT_CONCURRENCY` |
| Search | `HNSW_EF_SEARCH`, `QUERY_CACHE_MAX_SIZE`, `QUERY_CACHE_TTL_SECONDS`, `QUERY_EXPANSION_CACHE_SIZE`, `QUERY_EXPANSION_TTL_SECONDS`, `SEARCH_TYPE_GATE_MODE`, `SEARCH_FUZZY_BACKFILL_ENABLED`, `SEARCH_RESULT_CACHE_ENABLED`, `SEARCH_PRE_EXPAND_ENABLED`, `SEARCH_CACHE_TTL_SECONDS`, `SEARCH_CACHE_PER_PAGE`, `SEARCH_CACHE_PAGES` |
| Server sizing (cost calculator, worker slots) | `SERVER_NAME`, `SERVER_CORES`, `SERVER_SIZE_GB`, `SERVER_PRICE_BDT`, `SERVER_DURATION_DAYS` |
| Runtime switches | `DEV_MODE` (never in production), `RUN_SCHEDULERS_IN_API`, `APP_TIMEZONE` (compose, default `Asia/Dhaka`), `BACKEND_BIND_ADDR` (compose) |

The OpenAI key is **not** an environment variable: it is added in Console → AI API and stored encrypted in the
database.

## 3. Database schema

There is no migration tool in use (`alembic/versions/` is empty and nothing runs Alembic). On every API start:

1. `Base.metadata.create_all()` creates missing tables (never alters existing ones).
2. `app/bootstrap/postgres.py` `add_missing_columns()` runs idempotent `ALTER TABLE … ADD COLUMN IF NOT EXISTS`
   statements for columns added later, then creates indexes.

To add a column to an existing table: add it to the model **and** add an `ADD COLUMN IF NOT EXISTS` statement to
`add_missing_columns()`. Renames, type changes and drops need a hand-written statement there (or a manual SQL
step agreed with the operator). The files in `sql/` are old one-off scripts and are not run by anything.

## 4. CI

`.github/workflows/ci.yml` runs on every pull request and on pushes to `develop` and `production`:

- `checks`: `ruff check app scripts` (ruff 0.17.6), `python scripts/arch_lint.py`, `python -m compileall -q app scripts`.
- `tests`: Postgres (pgvector 0.8.7-pg16) and two Redis services, then `python -m pytest tests -q -p no:warnings`
  with `NX_FAIL_ON_SKIP=1`.

Deploying is manual; CI does not deploy.

## 5. Release flow

1. Feature branch off `develop` → PR into `develop` (`checks` and `tests` must pass) → merge.
2. Release PR `develop → production` (`checks` and `tests` must pass) → merge. Both branches are protected, see [security.md](security.md#10-repository-protection-github-ruleset).
3. On the server, update and rebuild (below).

The frontend is released the same way from its own repository. When an API response shape changes, release and
deploy the backend first.

## 6. Updating the server

Run by the operator on the server, in the backend checkout:

```bash
git fetch origin
git checkout production
git pull --ff-only origin production      # use `git reset --hard origin/production` only when history was rewritten
docker compose up -d --build --force-recreate backend arq-worker
docker compose ps
curl -s http://127.0.0.1:8000/health
```

Add `redis-cache` (or another service) to the `up` line when its compose definition changed. Never use
`docker compose down -v` on production: it deletes the database and Redis volumes.

## 7. Server helpers

- `scripts/ops/install_host_agent.sh` installs `scripts/ops/host_agent.py` in the server user's crontab (every
  minute). It writes Docker disk usage, container states and running commits to `logs/ops/host_status.json` and runs
  the console's **Clean up** (`docker builder prune -f`, `docker image prune -f`). It never touches containers,
  volumes, media or `.env`.
- `scripts/ops/report.sh` prints a read-only report (containers, resources, Docker disk, recent errors) when the
  backend itself is down.
