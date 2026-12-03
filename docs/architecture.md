# Architecture

How the backend is organised, what each part does and how a request or a customer message moves through it.
Paths are relative to the repo root.

## 1. The product in one paragraph

A **Page** is one online shop (one Facebook Page). Its **owner** uploads products; the **super admin** approves
them, which runs AI enrichment so the bot can find them. When a customer writes to the Page on Messenger, Meta
calls `POST /webhook`; the **ARQ worker** runs the message through the bot pipeline (gates → commands → AI) and
replies through the Meta Send API. Customers build a cart and place orders through a form in Messenger; the owner
approves or cancels them in the panel; a daily job exports orders to the owner's Google Sheet. The super admin
assigns subscription plans (product slots + message credits + server days). **Managers** are sales accounts that
register Pages and request subscriptions.

## 2. Processes

| Process | Entry point | Role |
|---|---|---|
| API | `app/main.py` (uvicorn, `Dockerfile` CMD) | HTTP API for the three panels, Meta/Google callbacks, webhook intake |
| Worker | `app/worker_settings.py` (`arq app.worker_settings.WorkerSettings`) | Webhook message processing, product enrichment, CSV import, scheduled jobs |
| Postgres 16 + pgvector | `docker-compose.yml` `postgres` | All durable data, product vectors |
| `redis` | `REDIS_URL` | ARQ queue, rate-limit counters, refresh-token revocation, dedup, timers, notification and job-progress buses, small caches |
| `redis-chat` | `CHAT_REDIS_URL` | The bot's short chat memory (`app/integrations/chat_memory.py`), memory only, 24 h TTL |
| `redis-cache` | `LIST_CACHE_URL` | First page of default list views (`app/core/list_cache.py`), memory only; lists fall back to Postgres if it is down |
| nginx | `nginx/default.conf` | TLS (Cloudflare origin cert), per-IP rate limits, proxies `api.nuronixis.com` to the API |

`RUN_SCHEDULERS_IN_API=1` additionally runs the subscription sweep inside the API process
(`app/modules/bot/services/schedulers.py`); normally the worker owns all scheduled work.

## 3. Startup sequence (`app/main.py`)

1. `load_dotenv()`, `log_portal.setup("backend")` (file logging, see [observability.md](observability.md)).
2. `bootstrap.enable_extensions` — `vector`, `pg_trgm`, `pgcrypto`.
3. `Base.metadata.create_all` — creates missing tables only.
4. `bootstrap.run_startup` (`app/bootstrap/__init__.py`): `add_missing_columns` (idempotent `ALTER TABLE … IF NOT
   EXISTS`), `create_indexes` (HNSW / GIN / trigram), `ensure_unique_meta_page_id`, `sync_admin_from_env`
   (super admin from `ADMIN_EMAIL`/`ADMIN_PASSWORD`), `encrypt_plaintext_meta_credentials`, `kill_orphaned_jobs`,
   FAQ seed, order-total backfill.
5. Middleware: CORS (`CORS_ORIGINS`), `RequestContextMiddleware` (request id + access log), slowapi limiter,
   global exception handlers.
6. Routers (45 `include_router` calls), static mounts `/media/site` and `/media/page-photos`, `/health`,
   `/api/log/frontend`.

The worker's `on_startup` (`app/worker_settings.py`) erases legacy per-page log files, re-subscribes connected
Pages to message echoes, recomputes Maintenance due times and queues the next order export.

## 4. Layering and module rules

Every feature module under `app/modules/<domain>/` has three layers:

```
routers/       HTTP only: dependencies (auth, ListParams), request models, ok()/paginated() responses
services/      business rules; the only layer other modules may call
repositories/  all SQLAlchemy queries for that module's tables
```

`scripts/arch_lint.py` (run in CI) enforces:

1. No `db.query(` outside `app/modules/*/repositories/` (and bootstrap).
2. No import of another module's `repositories` — cross-module reads go through that module's service.
3. No `openai` or Meta Graph SDK imports outside `app/integrations/`.
4. `app/main.py` only wires (may import core, shared, integrations, module routers, scheduler files, bootstrap).
5. File size: over 900 lines is a violation, over 600 a warning (`SIZE_ALLOWLIST` only shrinks).

Shared building blocks:

| Path | What |
|---|---|
| `app/core/api_response.py` | `ok()`, `paginated()`, `ApiErrorResponse` — the only response shapes |
| `app/core/list_query.py` | `ListParams`, `list_params`, `search`, `sorted_by`, `paginate` — the server-side list contract |
| `app/core/list_cache.py` | Redis cache for page 1 of default list views, invalidated by `bump(scope)` |
| `app/core/auth.py` | JWT issue/verify, `get_current_admin` / `get_current_manager` / `get_current_page` |
| `app/core/database.py` | Engine, `SessionLocal`, `get_db` |
| `app/core/settings.py` | `pydantic-settings` config read from the environment |
| `app/core/secret_box.py` | `EncryptedText` column type (Fernet) for Meta credentials |
| `app/core/rate_limiting.py` | slowapi limiter on Redis |
| `app/core/log_portal.py` | JSON-lines logs under `logs/`, redaction, error reporting |
| `app/constants.py` | Status enums (review, subscription, ledger, order, job, webhook) |
| `config/bot_messages.json` | Every customer-facing bot text, read via `app.modules.bot.messages.msg.get("cat.key")` |
| `config/product_attribute_schemas.json` | Attribute vocabularies per business type (loader `catalog/services/attribute_schemas.py`) |

## 5. Modules

| Module | Responsibility | Key files |
|---|---|---|
| `auth` | Admin and page login, token refresh/logout, admin-only API docs, Turnstile human check | `routers/auth_routes.py`, `routers/docs_routes.py`, `services/auth_service.py` |
| `admin` | Super admin: pages, managers, overview, AI API keys and errors, notifications (admin, manager, page; SSE streams), deletion requests; manager panel | `routers/admin.py`, `admin_ai_api.py`, `manager_panel.py`, `notification_routes.py` |
| `pages` | A Page's own panel: dashboard, inbox, orders, live products, business profile, bot on/off, notifications; Meta OAuth connect and Meta's public callbacks | `routers/page*.py`, `meta_public.py`, `services/meta_oauth_service.py`, `bot_switch_service.py` |
| `catalog` | Products and variants, uploads and CSV import, admin review, AI enrichment, attribute schemas, search (cascade + adaptive vector), job tracking | `services/product_upload_enrichment.py`, `enrichment_worker.py`, `csv_import_*.py`, `search/` |
| `bot` | Webhook intake, message combiner, Messenger pipeline, AI decision engine, chat memory, tester context | `routers/webhook.py`, `services/webhook_worker.py`, `services/messenger/`, `services/ai/` |
| `customers` | Orders (groups + sections), review actions, stock, waiting-for-owner handoffs, order export/fetch with Google Sheets, customer erasure, lifetime totals | `services/order_review.py`, `order_sheet_export.py`, `waiting_service.py` |
| `billing` | Bundle packs (plans), subscription assignment, entitlement ledger, lifecycle (active → halted → grace → delete), purchases and PDF invoices, cost accounting, server capacity | `services/subscription_service.py`, `subscription_lifecycle_service.py`, `invoice_service.py` |
| `sheets` | Google account connect, spreadsheet layout | `services/google_connect_service.py`, `sheet_layout.py` |
| `ops` | System Monitor, access tokens (`nxops_…`), Bot Tester and Test Lab, scheduler and Maintenance job, log maintenance, error tracker | `routers/ops.py`, `tester.py`, `services/scheduler_service.py`, `maintenance_service.py` |
| `site` | Public home page content, branding, legal pages, FAQ, shop reviews, Meta review guide; their admin editors | `routers/site.py` |

`app/integrations/` holds every external system and Redis-backed store: `openai_client.py` (single OpenAI entry,
circuit breaker), `ai_key_store.py` (active OpenAI key read from the DB, cached 30 s, version bump via Redis),
`meta_graph.py`, `google_sheets.py`, `arq_queue.py`, `chat_memory.py`, `notify_bus.py`, `job_progress_bus.py`,
`token_revocation.py`, `redis_dedup.py`, `turnstile.py` and others.

## 6. Data model

Tables are defined in `app/models/` (one file per area). Almost every shop-owned table has `page_id` →
`pages.id` with `ON DELETE CASCADE`, so deleting a Page removes its data.

| File | Tables | Notes |
|---|---|---|
| `accounts.py` | `admins`, `pages`, `business_profiles`, `meta_deletion_requests`, `account_deletion_requests`, `manager_requests` | `admins.role` is `super_admin` or `manager`. `pages` holds the page login, encrypted Meta credentials, `llm_enabled`, `bot_off_by`, `session_epoch`, lifetime order totals, `manager_id` |
| `catalog.py` | `products`, `upload_jobs`, `failed_products`, `job_trackers`, `stock_requests`, `attribute_types`, `product_codes` | `products` carries `review_status`, enriched metadata (JSONB), vectors (`vec_identity`, `vec_semantic`, `vec_full`), `resolved_vertical`; variants are rows sharing a product |
| `customers.py` | `conversation_sessions`, `order_groups`, `orders`, `order_items`, `flagged_customers`, `webhook_events`, `page_customers` | An `order_group` (customer-facing 11-digit Luhn `order_code`) has up to two `orders` sections: `normal` and `preorder` |
| `billing.py` | `bundle_packs`, `global_config`, `page_accounts`, `purchases`, `subscription_periods`, `entitlement_ledger`, `page_cost_summary` | `page_accounts` holds the subscription state; the ledger records every slot/message grant and use |
| `ai.py` | `ai_credentials`, `ai_api_errors` | OpenAI keys (encrypted) and grouped AI errors |
| `ops.py` | `system_stats`, `system_errors`, `ops_tokens`, `tester_runs`, `ops_access_logs`, `admin_notifications` | Tokens store only a SHA-256; notifications serve admin, manager and page recipients |
| `sheets.py` | `google_sheet_links`, `scheduled_jobs` | One sheet link per Page (or the super admin's, `page_id` null) |
| `site.py` | `site_faqs`, `shop_reviews` | Public site content |

Main status values (`app/constants.py`):

- Product `ReviewStatus`: `pending → submitted → processing → live`, or `rejected` / `failed`.
- `SubscriptionState`: `inactive`, `active`, `halted` (messages used up), `grace` (plan ended; data deleted after
  `global_config.grace_period_days`).
- `OrderStatus`: `awaiting_admin_review`, `awaiting_payment_correction`, `preorder`, `confirmed`, `cancelled`.
- `JobTrackerStatus`: `pending`, `processing`, `completed`, `failed`.

## 7. Main workflows

### 7.1 Customer message → bot reply

```
Meta → POST /webhook (bot/routers/webhook.py)
  ├─ verify X-Hub-Signature-256 with META_APP_SECRET (bypassed only when DEV_MODE is set and no secret)
  ├─ webhook_service.process_webhook_payload (in a thread): dedup, audit rows
  ├─ combiner.try_buffer: free text waits BOT_COMBINE_QUIET_SECONDS for more messages from the same customer
  └─ enqueue process_webhook_event_task / flush_combined_messages_task on ARQ, answer 200 within Meta's budget
Worker: bot/services/webhook_worker.py
  └─ messenger/orchestrator.process_messaging_event
       ENTRY_STAGES (messenger/pipeline/chain.py): bot_off_gate, owner_hold_gate, subscription_gate,
                     hard_length_gate, post_link_stage, attachment_stage
       TEXT_STAGES:  text_guards, order_form, waiting_customer, direct_name, command_routing, place_order,
                     order_code, cart_lines, digits_guard, ai_fallback
       ai_fallback → bot/services/ai/engine.handle: product search → context (chat_memory) → one structured
                     OpenAI decision → validate → executor (reply, cart change, handoff) → messenger/send.py
```

Each stage either answers (returns True) or passes the message on. The bot answers only when
`pages.llm_enabled` is true **and** `pages.bot_off_by` is empty (`pages/services/bot_switch_service.py`). A sent reply
uses a message credit (`messenger/send.py` → `page_account_service.decrement_message`; ledger reason `message_consume`). When the bot cannot help
(cancel, refund, complaint, a person wanted) the customer goes to "Waiting for you"
(`customers/services/waiting_service.py`) and the bot stays silent for them for up to 24 hours.

### 7.2 Product upload → live

1. Owner uploads (form or CSV) — `catalog/routers/page_product_upload.py`; CSV rows are checked by
   `csv_import_service.py`, rows with the same name become variants. Each upload uses a product slot.
2. Owner submits; super admin reviews in `catalog/routers/admin_product_upload.py`.
3. Approve → `review_status=processing`, ARQ `enrich_upload_task` / `enrich_bulk_task`
   (`catalog/services/enrichment_worker.py`) → `product_upload_enrichment.enrich_group`: one LLM normalisation
   (attributes from the page's business-type schemas) + one embeddings call → `live`.
4. Failure → `failed_products` and a slot refund (`failed_product_refund`); the hourly Maintenance marks products
   stuck in `processing` as failed. Progress is streamed over SSE (`/api/*/jobs/{id}/stream`, `job_progress_bus`).

### 7.3 Order lifecycle

Cart (kept in `conversation_sessions.session_context`) → "place order" → Messenger order form → `order_group` with `normal` and/or `preorder`
sections, status `awaiting_admin_review` → owner approves (`confirmed`, stock taken), cancels (stock returned) or
asks for a payment correction (`customers/services/order_review.py`). Confirmations add to the lifetime totals on
`pages` (`order_totals.py`). The **order export** (`order_sheet_export.py`, daily at the time the super admin
picks) writes every order to the owner's Google Sheet and deletes it from the system; the owner can **fetch**
unconfirmed orders and preorders back (`order_sheet_fetch.py`).

### 7.4 Subscription lifecycle

Super admin assigns a bundle pack (`billing/services/subscription_service.py`): resets `server_paid_until`,
`messages_remaining`, slots and state atomically and writes a `purchases` row. Running out of messages → `halted`
(event-driven). Plan end → `grace`; after `grace_period_days` in grace the Page's data is hard-deleted
(`subscription_lifecycle_service.py`, run by the hourly Maintenance job).

### 7.5 Meta and Google connect

- Owner connects a Facebook Page with Facebook Login for Business (`pages/services/meta_oauth_service.py`); the
  callback `GET /api/meta/oauth/callback` binds the Page; state travels through Redis only. Meta's deauthorize
  and data-deletion callbacks are public routes in `pages/routers/meta_public.py`.
- Owner (or the super admin for the customers sheet) connects Google (`sheets/services/google_connect_service.py`);
  `GET /api/google/oauth/callback` creates the spreadsheet and redirects back to the panel.

## 8. Scheduled work

Registered in `app/worker_settings.py` (`WorkerSettings.functions` and `cron_jobs`), described in
`app/modules/ops/services/scheduler_service.py` (`JOBS`) and shown in Console → System → Schedulers.

| Job | When | What |
|---|---|---|
| Maintenance (`maintenance_service.STEPS`) | ARQ cron, every hour at minute 13 | Page deletions, subscriptions, stuck products, Bot Tester data (> 24 h), customer data (24 h after last message; orders kept), Test Lab logs, table retention (errors 7 d, token audit 30 d), order-export safety net |
| Order export | One queued ARQ job at the exact daily time chosen by the super admin (`scheduled_run_task`) | See 7.3 |
| Exact steps | `exact_steps_task` | Page deletions and plan changes at their exact time |
| Log guard | `logs_guard_task`, enqueued when free disk or the log budget is exceeded | Early log cleanup |

ARQ defaults: `job_timeout` 2 h, `max_tries` 3, `max_jobs` from `SERVER_CORES` (fallback 4).

## 9. Integration with the frontend

The frontend (`nuronixis-frontend`) calls this API with `Authorization: Bearer <access token>` and expects the
`ApiResponse` envelope. Three panels map to three token types: super admin (`type=admin`, role `super_admin`) →
`/api/admin/*`; manager (`type=admin`, role `manager`) → `/api/manager/*`; page owner (`type=page`) →
`/api/page/*`. Server-side tables use `?offset&limit&q&sort&order` and read `data.items` + `data.pagination`.
Which screen calls which endpoint is listed in the frontend's `docs/api-usage.md`; the endpoint list is in
[api.md](api.md).
