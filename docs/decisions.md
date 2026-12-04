# Decisions

Important technical decisions that shape the backend. Each entry records what was decided, why, and what it means
for new work. Dates are given only where they are known; older decisions are taken from the code and its comments.

Add a new entry (newest first) in the same PR as the change that makes the decision. Format:

```
## D<n>. <title>
- Status: Accepted | Superseded by D<m>
- Date: YYYY-MM-DD or "not recorded"
- Context: the problem
- Decision: what we do
- Consequences: what follows for code and operations
- Source: files that implement it
```

---

## D17. Secrets and database connection have no public fallback
- Status: Accepted · Date: 2026-12-04
- Context: a missing `SECRET_KEY` or database password silently fell back to a value published in the repository.
- Decision: the backend refuses to start without `SECRET_KEY` (32+ characters, not the old placeholder) or `DATABASE_URL`; compose refuses to run without `POSTGRES_PASSWORD`.
- Consequences: a server must set these in `.env` before it can start. Changing a value needs no code change.
- Source: `app/core/settings.py`, `app/core/database.py`, `docker-compose.yml`. PRs #754, #757.

## D18. Protected branches are enforced by a GitHub ruleset
- Status: Accepted · Date: 2026-12-04
- Context: nothing stopped a direct push to `develop` or `production`, or a merge without CI.
- Decision: a ruleset on both branches requires a pull request and the `checks` and `tests` checks, and blocks deletion and force pushes ([security.md](security.md#10-repository-protection-github-ruleset)).
- Consequences: every change goes through a PR with green CI. The rules live in GitHub settings, not in the code.

## D16. Repository history restarted from one commit
- Status: Accepted · Date: 2026-12-03
- Context: secrets had been committed in the old history.
- Decision: the repository was restarted with a single "fresh start" commit (`8fe80a4`).
- Consequences: servers holding the old history update once with `git reset --hard origin/production`. Older issue
  and PR numbers still exist on GitHub but their commits are not in this history.

## D15. Every list is paged, searched and sorted on the server
- Status: Accepted · Date: not recorded
- Context: panels loaded whole tables and filtered them in the browser.
- Decision: one contract — `ListParams` / `paginated()` (`app/core/list_query.py`), allowed sort fields per endpoint,
  page 1 of default views cached in `redis-cache` (`app/core/list_cache.py`).
- Consequences: new list endpoints must use it; `tests/test_list_endpoints_guard.py` enforces it.

## D14. Three separate Redis instances
- Status: Accepted · Date: not recorded
- Context: the ARQ queue must never lose keys, while chat memory and caches may.
- Decision: `redis` (durable, AOF) for the queue and shared state; `redis-chat` (memory only, LRU) for the bot's
  chat memory so message text never reaches disk; `redis-cache` (memory only, LRU) for list caching.
- Consequences: a cache outage never fails a request; chat memory loss only makes the bot forget recent turns.
- Source: `docker-compose.yml`, `app/integrations/chat_memory.py`, `app/core/list_cache.py`.

## D13. Orders leave the system through a daily Google Sheets export
- Status: Accepted · Date: not recorded
- Context: keep the database small and give owners their records in a tool they already use.
- Decision: the order export writes each Page's orders to its own spreadsheet and deletes them; owners can fetch
  unconfirmed orders and preorders back. Lifetime totals are stored on `pages` so they survive deletion.
- Source: `customers/services/order_sheet_export.py`, `order_sheet_fetch.py`, `order_totals.py`.

## D12. Successful webhook records live in Redis, failures in Postgres
- Status: Accepted · Date: not recorded
- Context: one database write per message was the largest write load.
- Decision: each webhook record is written once at the end with its final status; handled ones go to Redis for 24 h,
  failed ones to `webhook_events` in one statement.
- Source: `bot/services/webhook_service.record_webhook_events`, `integrations/webhook_recent.py`.

## D11. Scheduled work runs in the worker: one hourly Maintenance job plus exact-time jobs
- Status: Accepted · Date: not recorded
- Decision: cleanup steps run in turn inside one hourly ARQ cron job (`maintenance_service.STEPS`); the order export
  and Page deletions / plan changes are queued for their exact time. `run_at_startup` is not used because it is not
  de-duplicated across workers.
- Source: `app/worker_settings.py`, `ops/services/scheduler_service.py`, `maintenance_service.py`.

## D10. Webhook messages are processed by the ARQ worker
- Status: Accepted · Date: not recorded
- Context: Meta expects an answer within a few seconds; the AI pipeline can be slower.
- Decision: `POST /webhook` verifies, records and enqueues; the worker processes. Quick bursts are combined into
  one answer (`BOT_COMBINE_QUIET_SECONDS`).
- Source: `bot/routers/webhook.py`, `bot/services/webhook_worker.py`, `bot/services/combiner.py`.

## D9. The bot is a chain of small stages, then one structured AI decision
- Status: Accepted · Date: not recorded
- Decision: gates and commands are handled by deterministic stages (`messenger/pipeline/chain.py`); only free text
  reaches the AI engine, which makes one structured decision that is validated before it is executed.
- Consequences: new commands are new stages; AI failures fall back instead of breaking the reply.
- Source: `bot/services/messenger/`, `bot/services/ai/`.

## D8. Customer-facing bot text is in `config/bot_messages.json`
- Status: Accepted · Date: not recorded
- Decision: every sentence a customer can read comes from the message catalog via `msg.get("category.key", …)`;
  small formatting fragments inside loops stay in code.
- Source: `config/bot_messages.json`, `app/modules/bot/messages/`.

## D7. Product attributes are schema-driven per business type
- Status: Accepted · Date: not recorded
- Decision: vocabularies live in `config/product_attribute_schemas.json` (one key per business type, parity with
  `pages/services/business_types.py`); enrichment, query analysis and the attribute filter all read it.
- Consequences: a new vertical or attribute is a JSON change, not a code change.

## D6. The OpenAI key is stored in the database, not in `.env`
- Status: Accepted · Date: not recorded
- Decision: keys are added in Console → AI API, stored encrypted, cached per process for 30 s, and changes reach all
  processes through a Redis version number.
- Source: `app/integrations/ai_key_store.py`, `admin/services/ai_credential_service.py`.

## D5. Third-party credentials are encrypted at rest
- Status: Accepted · Date: not recorded
- Decision: `EncryptedText` (Fernet, `META_CREDENTIALS_KEY`) for Meta page tokens, app secrets and AI keys; plain
  rows are encrypted on startup.
- Source: `app/core/secret_box.py`, `app/bootstrap/credentials.py`.

## D4. No migration tool; additive schema changes at startup
- Status: Accepted · Date: not recorded
- Decision: `create_all()` plus idempotent `ADD COLUMN IF NOT EXISTS` statements in `bootstrap/postgres.py`.
- Consequences: destructive changes need a planned manual step; see [deployment.md](deployment.md#3-database-schema).

## D3. Subscription plans are not seeded
- Status: Accepted · Date: not recorded
- Context: seeded guesses for prices were misleading once the cost calculator existed, and seeding was insert-only,
  so wrong values stuck.
- Decision: bundle packs are created by the super admin in the panel; `global_config` falls back to code defaults.
- Source: `app/bootstrap/__init__.py`, `app/core/global_config.py`.

## D2. API docs require the admin login
- Status: Accepted · Date: not recorded
- Decision: FastAPI's default docs are disabled; `/docs`, `/redoc`, `/openapi.json` are served behind the admin login.
- Source: `app/main.py`, `auth/routers/docs_routes.py`.

## D1. Clean Architecture with module boundaries checked in CI
- Status: Accepted · Date: not recorded
- Decision: `routers → services → repositories` per module; cross-module access only through services; external SDKs
  only in `app/integrations/`; every response through `ok()` / `paginated()`.
- Source: `scripts/arch_lint.py`, `app/core/api_response.py`.
