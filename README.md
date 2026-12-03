# Nuronixis Backend

FastAPI backend for Nuronixis, a SaaS that answers Facebook Messenger customers for online shops ("Pages") with
an AI sales bot. It holds each shop's product catalog, takes orders through Messenger, and serves three panels in
the frontend: the super admin console, the manager panel and the shop owner's panel.

- Frontend: [`nymul-islam-moon/nuronixis-frontend`](https://github.com/nymul-islam-moon/nuronixis-frontend)
- Project docs: [`docs/`](docs/) — start with [`docs/architecture.md`](docs/architecture.md)
- AI agents: read [`AGENTS.md`](AGENTS.md)

## Stack

Python 3.12 · FastAPI · SQLAlchemy 2 · PostgreSQL 16 with pgvector and pg_trgm · Redis 7 (three instances) ·
ARQ worker · OpenAI (chat + embeddings) · Meta Graph API · Google Sheets API · nginx in front (production).

## Prerequisites

- Docker and Docker Compose (normal way to run it), or for running tests locally:
  Python 3.12, PostgreSQL 16 with the `vector` extension, Redis 7.
- A `.env` file in the repo root (never committed). The variables are listed in
  [`docs/deployment.md`](docs/deployment.md#environment-variables).

## Run with Docker

```bash
docker compose up -d --build          # backend, arq-worker, postgres, redis, redis-chat, redis-cache, nginx
curl http://localhost:8000/health     # {"success":true,"message":"Service is healthy.","data":{}}
docker compose logs -f backend        # or arq-worker
```

The API listens on `127.0.0.1:8000`; Postgres on `127.0.0.1:55432`. Tables are created on startup (there is no
migration tool, see [`docs/deployment.md`](docs/deployment.md#database-schema)). The super admin account is created
from `ADMIN_EMAIL` / `ADMIN_PASSWORD` on every start. API docs (`/docs`, `/redoc`, `/openapi.json`) ask for the
admin login.

## Checks and tests

These are the commands CI runs (`.github/workflows/ci.yml`):

```bash
pip install ruff==0.17.6 && ruff check app scripts
python scripts/arch_lint.py
python -m compileall -q app scripts
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests -q -p no:warnings      # needs Postgres + Redis, see docs/testing.md
```

## Repository layout

```
app/
  main.py            wiring only: middleware, routers, static mounts
  worker_settings.py ARQ worker entry (task registry + cron)
  bootstrap/         startup steps: extensions, missing columns, indexes, admin sync
  core/              settings, auth, DB session, ApiResponse, list paging, rate limits, logging
  integrations/      every external system and Redis store (OpenAI, Meta, Google, ARQ, caches)
  models/            SQLAlchemy tables
  modules/<domain>/  routers/ → services/ → repositories/  (admin, auth, billing, bot, catalog,
                     customers, ops, pages, sheets, site)
  shared/            small pure helpers (codes, cost tracking, redaction)
config/              bot_messages.json, product_attribute_schemas.json
scripts/             arch_lint.py, ops/ (host helper, report)
tests/               pytest suite
nginx/default.conf   production reverse proxy
```

## Contributing

git-flow: `feature/*` off `develop`, PR into `develop`, release with a `develop → production` PR. Single-line
commit messages. Details in [`AGENTS.md`](AGENTS.md) and [`docs/plans/README.md`](docs/plans/README.md).
