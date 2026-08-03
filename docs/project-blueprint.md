# CueBee — Project Blueprint

The single source of truth for what this project is, what's built, what isn't, and what to build next. Every feature belongs to exactly one section below; every section carries a **Done** / **Pending** / **Optimizations pending** breakdown so we can attack one section at a time.

- **Goal in one line:** an end customer messages a merchant's Facebook page → the bot returns the correct product with the correct answer.
- **Business model in one line:** 100K merchants at modest per-seat profit, not 10K at a large one.

---

## 0. Non-negotiables

- **AWS only.** Start with one EC2 (FastAPI + Postgres + Redis co-located). RDS at ~100 merchants, ElastiCache at ~1,000. No S3, no self-hosted anything.
- **OpenAI GPT only.** No local LLM. `text-embedding-3-small` (1536 dims) for every embedding. `gpt-4o-mini` for structured extraction. `gpt-4o` reserved for the intent classifier / business-info answering.
- **PostgreSQL is the single source of truth.** Everything else (Redis, in-process caches) is a derivable optimization.
- **All LLM cost logged** to `cost_logs` with USD and BDT side-by-side.
- **Embeddings ship from day one** — no "without-embeddings" version.
- **English catalogs.** Merchants upload product data in English. Customer messages can be Bangla / English / Banglish — enrichment covers translation.
- **Text search only.** No image search v1 or v2.
- **Full DB reset on every schema change** (`docker compose down -v && docker compose up -d`). No `ALTER TABLE`, no Alembic. Reset is idempotent and cheap in dev.

---

## 1. Architecture

### Ownership hierarchy (recently corrected, section 8 depends on this)

```
Admin  ─(seeded from .env)
Customer (merchant)
  └── Page (Facebook shop) ─── the ownership root for everything below
        ├── BusinessProfile    (address, delivery, payment, catalog summary)
        ├── PageAccount        (server tier, product slots, message balance)
        ├── Purchase[]         (audit log)
        ├── CostLog[]          (per-operation LLM / embedding costs)
        ├── UploadJob[]        (CSV upload runs)
        ├── FailedProduct[]    (rows that couldn't be stored)
        ├── Product[]          ⇐ Products belong to Page, NOT Customer
        ├── CustomerProfile[]  (one per end-customer PSID on this page)
        │     └── Cart / Order
        └── ConversationSession[]  (per-(psid, page) recency + language + phase)
```

The `Product / CustomerProfile / ConversationSession → Page` migration is done (Aug 2026). A merchant with two pages has two independent catalogs and two independent customer bases.

### Layer rules (Clean Architecture)

```
models.py          →  repositories/       →  services/           →  routers/
(SQLAlchemy)          (all db.query)          (business logic)      (thin HTTP)
```

- **No `db.query()` in routers or in `main.py`.** Enforced today (0 violations in `routers/*` after the Aug refactor).
- **No business logic in routers.** Routers parse → call service → wrap in `ok()` / raise `HTTPException`.
- Two service folders exist: `services/` (customer-facing business logic — messenger, intent, search, ingest, adaptive/*) and `services_admin/` (admin-facing CRUD services). Historic split; both count as service layer.

### Runtime tech stack

- FastAPI + Uvicorn (backend)
- PostgreSQL 16 + `pgvector 0.5+` + `pg_trgm` (DB)
- React 18 + Vite + Tailwind v3 (frontend admin)
- nginx (reverse proxy)
- Docker Compose (dev orchestration)
- JWT + bcrypt (auth)
- OpenAI (LLM + embeddings)

---

## 2. Auth

**Purpose:** three distinct login flows for three actor types, each with its own JWT + Bearer scheme in `app/auth.py`.

| Actor | Endpoint | Token audience | Purpose |
|---|---|---|---|
| Admin | `POST /admin/login` | `type=admin` | Single operator — CRUD everything |
| Page operator | `POST /page/login` | `type=page` | Per-shop dashboard (products, orders, cache stats) |
| Merchant Customer | `POST /api/login` | `type=customer` | List of pages this customer owns |

### Done
- [x] Admin login (seeded from `.env` on every boot via `app/bootstrap.py`)
- [x] Page login (username is auto-generated on register, password admin-supplied)
- [x] Customer login (via `services_admin/customer_service.login` — no db.query in main.py)
- [x] JWT bearer schemes for all three (see `app/auth.py`)

### Pending
- [ ] Password reset flow for pages (admins can reset customer passwords already)
- [ ] Token refresh / rotation

### Optimizations pending
- None — this layer is small and stable.

---

## 3. Admin

**Purpose:** single-operator system. One admin row, seeded from `.env` on every startup, manages every merchant customer and every Facebook page.

### Data model
- `admins` table — one row, `email` + `password` hash from `ADMIN_EMAIL` / `ADMIN_PASSWORD`.

### Endpoints (done)
- `POST /admin/login` — issue JWT
- `GET /admin/me` — echo admin profile
- Customer CRUD — `GET/POST/PATCH/DELETE /admin/customers`, plus `/activate`, `/deactivate`, `/reset-password`
- Page CRUD — `POST /admin/customers/{cid}/pages`, `POST /admin/pages/{pid}/meta`, `/activate`, `/deactivate`, delete
- SKU catalog CRUD (see section 6)
- `PageAccount`, `Purchase`, `CostLog` admin views
- `FailedProduct` admin views (list/delete)
- `/admin/adaptive/*` — tier/status overview, product listing, reprocess, cache clear (see section 8)
- Product upload endpoint (`POST /admin/pages/{page_id}/products/upload`) — admin uploads on behalf of a page

### Pending
- [ ] Admin activity log surfaced in UI (data is in `system_log`, not queryable via API yet)
- [ ] Bulk actions in the admin UI (multi-select, batch delete/activate)

### Optimizations pending
- None specific to the admin layer.

---

## 4. Customer (Merchant)

**Purpose:** the business owner. Owns Pages. Does NOT own products directly (see section 8).

### Data model
- `customers` — `email` (unique) + password hash, `name`, `phone`, `is_active`.
- `pages.customer_id` — one-to-many.

### Endpoints (done)
- Admin CRUD (section 3)
- `POST /api/login` — customer login for the multi-page dashboard
- `GET /api/dashboard` — list of pages owned by this customer

### Pending
- [ ] Customer self-service: edit own profile
- [ ] Customer-side page create (currently admin-only per business decision — verify still desired)

### Optimizations pending
- None.

---

## 5. Page (Facebook Shop)

**Purpose:** the actual shop. One Page = one Facebook business page = one product catalog. The ownership root for every business object below (products, profiles, sessions, subscriptions, costs).

### Data model
- `pages` — belongs to `customers`. Holds Meta credentials, page login credentials, `is_active`, `llm_enabled`, `meta_page_id`, `page_username` (auto-generated).
- `business_profiles` — 1-to-1 with page; holds address, delivery, payment methods, catalog summary.

### Endpoints (done)
- Admin register/connect Meta/CRUD (section 3)
- `POST /page/login` — page operator login
- `GET /page/me` — page profile
- `GET /page/me/account` — SKU balances (section 7)
- `GET /page/me/costs` — cost logs for this page
- `GET/PUT /page/business-info` — business profile editor
- `page_username` supplied by the admin at registration (must be unique across all pages)

### Pending
- [ ] "Reconnect Meta" if the access token expires
- [ ] Webhook subscription health-check endpoint (Meta drops subscriptions periodically)

### Optimizations pending
- None.

---

## 6. SKU Catalog (Server Tiers / Product Packs / Message Packs)

**Purpose:** admin-managed pricing catalog. Three separately-priced SKUs replace the old bundled tiers.

- **SKU 1 — Server Access:** recurring monthly, mandatory. Determines catalog ceiling. `server_access_tiers` table.
- **SKU 2 — Product Pack:** one-time top-up, insert-only counter. `product_packs` table.
- **SKU 3 — Message Pack:** one-time top-up, stackable, no self-expiry. `message_packs` table.

### Done
- [x] All three tables + admin CRUD endpoints
- [x] Admin frontend pages for each (`ServerAccessTiers.jsx`, `ProductPacks.jsx`, `MessagePacks.jsx`)
- [x] Unique `code` field auto-generated by service layer (`tier_<slug>-<random>`, `pack_<slug>-<random>`, `msg_<slug>-<random>`) — admins no longer type codes

### Pending
- [ ] Auto-seed the reference SKU rows on fresh install (currently manual — see reference values in the appendix)
- [ ] Historical price change log (an admin edits a tier's price → today it silently mutates in place)

### Optimizations pending
- None.

### Reference values (paste into admin panel after fresh install — 12 rows total)

See **Appendix A: SKU reference values**.

---

## 7. Page Account & Purchases

**Purpose:** per-page SKU balance sheet + audit log. Every page has exactly one `page_accounts` row; every SKU purchase writes a `purchases` audit row.

### Data model
- `page_accounts` — `page_id`, `server_tier_id`, `server_paid_until`, `server_status` (`active | grace | lapsed`), `product_slots_purchased`, `product_slots_used`, `messages_remaining`, `messages_depleted_at`, `catalog_status`.
- `purchases` — immutable log: `page_id`, `sku_type`, `sku_ref_id`, `amount_paid_cents`, `payment_method`, `payment_ref`, granted amounts (snapshot).

### Done
- [x] `PageAccount` per-page create at page-connect
- [x] Purchase recording endpoint (admin)
- [x] `refresh_status()` service — recomputes `server_status` from `server_paid_until`
- [x] Upload gate reads `product_slots_purchased / used` before letting a CSV land
- [x] Bot webhook reads `messages_remaining` and hard-cuts at 0

### Pending
- [ ] Daily cron for `server_status` transitions (`active → grace → lapsed`) — currently computed on-read
- [ ] Grace-period notification email/webhook
- [ ] Merchant-facing "top up" flow (admin-only today)

### Optimizations pending
- None.

---

## 8. Product Upload Pipeline ⇐ CURRENT FOCUS

**Purpose:** get merchant products from CSV to DB with tier-adaptive normalization + multi-vector embeddings, page-scoped, failure-isolated.

### Data model
- `products` — belongs to `pages` (FK `page_id`, CASCADE). Unique on `(page_id, product_name)`.
- Adaptive columns: `normalization_tier` (thin/normal/heavy), `normalization_status` (ok/partial/failed), `normalization_notes` (JSONB), `identity_text` / `semantic_text` / `full_text`, `vec_identity` / `vec_semantic` / `vec_full` (all Vector(1536) with HNSW indexes).
- `upload_jobs` — `page_id`, `status`, `total`, `processed`, `failed`.
- `failed_products` — one row per row that couldn't land, with `stage` + `reason`.

### Pipeline (in code shape)

```
CSV upload → validate_rows (G1-G3)
           → dedup by (page_id, product_name)
           → tiktoken pre-flight (oversized rows → failed_products, no LLM spend)
           → per batch:
                classify (thin/normal/heavy)
                normalize (JSON-mode, per-tier prompt, truncation-repair loop)
                embed (bulk 1-2 OpenAI calls, chunk-and-pool for vec_full)
                storage gate (per-row insert, unique-constraint failures → failed_products)
           → generate_catalog_summary(page_id) → BusinessProfile
           → upload_job.status = done
```

### Done
- [x] Adaptive multi-vector pipeline in `app/services/adaptive/*` (classifier + normalizer + embedder + pipeline orchestrator)
- [x] `POST /admin/pages/{page_id}/products/upload` — validated, background-tasked
- [x] Tiktoken pre-flight cost estimate + upload gate (product slots)
- [x] Failure isolation: `stage=token_overflow` / `adaptive_pipeline` / `adaptive_vectors_missing` / `storage`
- [x] `enriched_metadata` JSONB stores the structured LLM output
- [x] Cost logging via `cost_logs` (adaptive_estimate + adaptive_normalize + adaptive_embed operations)
- [x] Page-scoped everywhere (Aug 2026 migration from customer-scoped)
- [x] `/admin/adaptive/*` observability + reprocess endpoint (limit=100 default, sync)
- [x] Frontend `AdaptivePipeline.jsx` — overview, tier/status breakdown, product listing, reprocess buttons, cache clear

### Pending
- [ ] **End-to-end smoke test** — the whole page-scoped pipeline has never run yet against a fresh DB with the current schema. First run will surface any leftover imports / field names / init issues.
- [ ] G4 (merchant cost-confirm gate) — spec exists in the appendix, not implemented; today the upload starts immediately after G1-G3 pass
- [ ] Image / photo attachments — deliberately not supported (see non-negotiables)

### Optimizations pending
- [ ] **Async / background reprocess.** Today `/admin/adaptive/reprocess` blocks the HTTP request until every selected product finishes. Capped at limit=100 for that reason. For real catalogs (5,000+ products) or scheduled nightly sweeps of `status=partial`, needs to return a `job_id` immediately + progress endpoint. Reuse the `UploadJob` pattern.
- [ ] Duplicate detection / merge on re-upload — today the second occurrence of a product_name silently skips. Could offer a "reupload = update price/stock" mode.
- [ ] Streaming upload (multipart chunked) for very large CSVs — 5 MB cap today (see G1 in appendix).

---

## 9. End-Customer (Facebook user via Messenger)

**Purpose:** track the actual end customer (the person messaging the shop). Everything here is per-page — the same real person messaging Page A vs Page B is a different PSID, so a different profile / session (correct per Facebook's page-scoped ID model).

### Data model
- `customer_profiles` — `page_id` + `psid` (unique together). Persists name/phone/address across orders; `trust_score` + `bot_enabled` for anti-abuse.
- `conversation_sessions` — `page_id` (FK) + `psid` (unique together). Tracks `last_message_at`, `last_intent`, `preferred_language`, `last_search_results`, `phase` (`discovery | product_search | checkout | checkout_confirm`).
- `carts` + `cart_items` — one active cart per customer_profile, 12-hour expiry.
- `orders` + `order_items` — draft → pending → confirmed / rejected / cancelled.

### Done
- [x] Eager profile create on first message (page-scoped)
- [x] Session tracking with per-turn phase updates
- [x] Cart flow: add / remove / list / expire
- [x] Order flow: draft → pending (with transaction_id) → confirmed / rejected / cancelled
- [x] Trust-score based auto-mute (bot_enabled=False if trust_score ≤ -3)
- [x] Language lock-in (`preferred_language="en"` once set, never reverts)

### Pending
- [ ] Admin UI to search / list `customer_profiles` across pages
- [ ] Order status change notifications back to the end customer (partial today)

### Optimizations pending
- None specific.

---

## 10. Bot Message Flow (Messenger Webhook)

**Purpose:** end customer → bot reply, in one webhook call. Owns intent classification, message-balance decrement, cart / order manipulation, product search, and reply sending.

### Flow

```
Meta webhook → resolve page by meta_page_id
             → LLM gate (customer_active + page_active + llm_enabled + product_count > 0
                         + server_status=active + messages_remaining > 0)
             → decrement message balance + log per-message cost
             → eager profile create + bot_enabled gate
             → attachment redirect (if any)
             → try_resolve_followup (session memory: cheap/expensive/this-one)
             → classify_intent (Seed → Cache → LLM → Unrecognized)
             → route to handler: greeting / business_info / catalog_overview /
                                 checkout_intent / cart_modify / order_intent /
                                 product_search / off_topic / switch_to_english / ...
             → send_text_message (Send API)
```

### Done
- [x] Whole flow above works end-to-end
- [x] 4-stage intent classification with seed-phrase + intent-cache short-circuits
- [x] Structured checkout form parsing (name / phone / address / transaction_id)
- [x] Business-info Q&A via LLM answering from `BusinessProfile` fields
- [x] Order confirm/reject/cancel side effects (stock optimistic-decrement if enabled)

### Pending
- [ ] Automated proactive messages (order shipped, delivery scheduled) — no scheduler wired yet
- [ ] Multi-attachment handling — today every attachment gets a polite redirect

### Optimizations pending
- Response variation (jittered templates so bot isn't pattern-detectable) — spec exists in appendix, mostly implemented, needs audit

---

## 11. Product Search

**Purpose:** given an end-customer query, return the correct product. Four-layer cascade — escalate only when the cheaper layer misses.

### Layers

| Layer | Method | Cost | When it wins |
|---|---|---|---|
| 1 EXACT | lowercase equality on `product_name` | 0 | User typed a full product name |
| 2 FUZZY | `pg_trgm` similarity | 0 | User typo'd or partially named it |
| 2.5 FULLTEXT | Postgres `to_tsvector` on `semantic_text` | 0 | Keyword overlap without perfect match |
| 3 ADAPTIVE | hybrid multi-vector + keyword rank | 1 embedding call (cached) | Indirect queries — "something for headache" |

Layer 3 combines `vec_identity` (0.30) + `vec_semantic` (0.50) + `vec_full` (0.15) + `ts_rank_cd` (0.05), thresholded at `combined ≥ 0.25`, HNSW `ef_search=80`.

### Done
- [x] All 4 layers wired via `app/services/search.py`
- [x] Query embedding cache (per-page, TTL 24h) in `app/cache.py`
- [x] Query expansion (Bengali translit + synonyms) with in-process LRU (2000 entries, 24h TTL) in `app/services/adaptive/query_expansion.py`
- [x] HNSW indexes on all 3 vector columns + GIN trgm on product_name + GIN full-text on semantic_text (all created idempotently by `app/bootstrap.py`)
- [x] Session-memory follow-ups: "cheap" / "expensive" / "this one" resolved without a new search

### Pending
- [ ] End-to-end verification against a real seeded catalog (upload pipeline must land first — see section 8)
- [ ] Category-anchor group tuning (`_CATEGORY_ANCHOR_GROUPS` in messenger.py) — current groups are heuristic, need real-query feedback

### Optimizations pending
- [ ] **Search quality harness** (`scripts/search_quality.py`). Fires 20-30 curated queries against a seeded page catalog, scores hit / miss / score-breakdown per query, prints a scoreboard. **This is the prerequisite for every other search-side tuning decision** — without numbers we can't rationally decide whether to change weights, tune thresholds, or invest in a reranker.
- [ ] **Cross-encoder reranker** (`bge-reranker-base` local, ~500MB). Rerank top-20 from multi-vector into top-5 shown. Typical lift: +8-15% NDCG@5 on indirect queries. Only build if the quality harness shows semantic scoring alone leaves gaps. Adds ~50-100ms per query. **Requires the harness first.**
- [ ] Tune Layer 3 weights (0.30/0.50/0.15/0.05) and `MIN_COMBINED_SCORE=0.25` — again, only meaningful with the harness as feedback loop.

---

## 12. Observability & Cost Tracking

**Purpose:** know what's happening, know what it cost, know why a merchant reply was wrong.

### Tables
- `cost_logs` — per-operation cost row (intent_classify, query_embed, adaptive_estimate, adaptive_normalize, adaptive_embed, webhook_message, ...). USD + BDT side-by-side. Per-page attribution.
- `system_log` (JSONL file, not DB) — structured event stream (upload stages, admin actions, gate blocks, webhook path).
- `convo_log` (JSONL file) — per-conversation LLM call record.

### Done
- [x] Every LLM call + every embedding call logs to `cost_logs`
- [x] Anchor per-message cost (0.051 BDT) logged for every webhook message
- [x] `system_log` middleware on all requests (`SystemLogMiddleware`)
- [x] Admin endpoint `GET /admin/pages/{pid}/costs` reads `cost_logs`
- [x] Adaptive pipeline overview surfaces query-expansion cache hit rate

### Pending
- [ ] Admin dashboard — spending over time (per-day, per-operation)
- [ ] Alert thresholds (e.g. "message balance < 1000 remaining")
- [ ] Log rotation for `logs/messages.jsonl` (currently unbounded, gitignored)

### Optimizations pending
- None.

---

## 13. Roadmap — Deferred Work (priority order)

The section-by-section pending lists above are exhaustive. This is the recommended attack order:

1. **Section 8 smoke test.** End-to-end upload with the new page-scoped schema — one small CSV, watch what lands. Fix whatever breaks. Everything else is downstream.
2. **Section 11 quality harness.** First step of any real search-quality work. Unblocks weights tuning + informs the reranker decision.
3. **Section 8 async reprocess.** Once catalogs get past ~100 products, the sync reprocess hits nginx timeouts.
4. **Section 11 weight tuning.** Once #2 gives numbers, adjust the 0.30/0.50/0.15/0.05 mix + `MIN_COMBINED_SCORE`.
5. **Section 6 auto-seed** the 12 SKU rows so fresh installs need zero manual admin setup.
6. **Section 11 cross-encoder reranker.** Only if #2 shows semantic + hybrid alone leaves gaps.
7. **Section 12 cost dashboard.** Purely visual layer over existing `cost_logs`.
8. **Section 8 duplicate-merge mode.** Merchant re-uploads → offer to update prices/stock instead of skipping.

---

## 14. What we deliberately do NOT do

Preserved from the v3 spec because they routinely come up:

- **No image search** (v1 or v2). Text only. Image hosting itself would blow the cost model.
- **No stock tracking** at the catalog level. Merchants don't keep it fresh; stale "out of stock" is worse than none.
- **No per-merchant CSV column mappers.** One canonical schema (Appendix B). Non-matching files are rejected.
- **No S3.** Postgres holds everything. Post URLs point to the merchant's Facebook post — Facebook hosts the image.
- **No non-English catalogs.** Merchants upload English; enrichment translates.
- **No `ALTER TABLE`.** Every schema change goes through `docker compose down -v && up -d`. Reset is idempotent (see `app/bootstrap.py`).

---

## Appendix A — SKU reference values

Paste these into the admin panel after a fresh install (until section 6's auto-seed lands). Prices are `price_cents = BDT × 100`.

### Server Access Tiers (3 rows)

| display_name | catalog_max | price_cents | duration_days |
|---|---|---|---|
| Basic | 200 | 65000 | 30 |
| Growth | 700 | 100000 | 30 |
| Pro | 2000 | 175000 | 30 |

### Product Packs (4 rows)

| display_name | product_slots | price_cents |
|---|---|---|
| 50 Product Slots | 50 | 15000 |
| 100 Product Slots | 100 | 25000 |
| 500 Product Slots | 500 | 100000 |
| 1,000 Product Slots | 1000 | 150000 |

### Message Packs (5 rows)

| display_name | messages | price_cents |
|---|---|---|
| 5,000 Messages | 5000 | 85000 |
| 20,000 Messages | 20000 | 290000 |
| 50,000 Messages | 50000 | 700000 |
| 100,000 Messages | 100000 | 1250000 |
| 200,000 Messages | 200000 | 2200000 |

Codes are auto-generated by the service — do not supply them.

---

## Appendix B — CSV Upload Contract

The canonical column schema every merchant uploads against.

### Accepted formats
`.csv` (UTF-8), `.xlsx` (first sheet), `.json` (array of objects). Max 5 MB.

### Column schema

| Column | Required | Type | Constraint |
|---|---|---|---|
| `product_name` | ✅ | string | 3-200 chars, English |
| `price` | ✅ | number | > 0, ≤ 10,000,000 BDT |
| `category` | ✅ | string | 0-100 chars |
| `stock` | ✅ | int | ≥ 0 |
| `description` | ✅ | string | 0-2000 chars |
| `post_link` | ✅ | URL | `http`/`https`, must be `facebook.com` domain |
| `discount_price` | — | number | > 0 and < `price` |
| Other columns | — | any | Passed through into `attributes` JSONB |

Column names are normalized (lowercase, spaces / hyphens → underscore). Unknown columns are captured under `attributes` rather than rejected.

### Six validation gates

| Gate | Level | Failure |
|---|---|---|
| G1 | File — extension / size / row count | Whole upload rejected |
| G2 | Column — required columns present, no duplicates | Whole upload rejected |
| G3 | Row — types + constraints + per-page dedup | Bad rows to `failed_products`; good rows continue |
| G4 | Cost pre-estimate + merchant confirm ⚠️ **not implemented** | Merchant cancels → upload discarded |
| G5 | Adaptive normalize — JSON schema + truncation-repair | Row → `failed_products` with `stage=adaptive_pipeline` |
| G6 | Storage — vector dim + unique constraint + transaction | Row → `failed_products` with `stage=storage` |

---

## Appendix C — Non-obvious operational notes

- **`docker compose down -v && up -d` is the reset.** No separate script. Bootstrap handles extensions, indexes, admin sync automatically. No product fixture is seeded (that was removed intentionally — admins-only rule).
- **The old `product-search-master-plan.md` was renamed to this file.** History preserved via `git mv` — `git log --follow docs/project-blueprint.md` shows all v1/v2/v3 spec commits.
- **`.env` is sacred.** Never edited, never deleted, never `git rm --cached`'d by tooling. Read-only for the assistant. See `backend/CLAUDE.md`.
- **Every schema change is followed by** `docker compose down -v && up -d`. The bootstrap rebuilds everything.
- **`gpt-4o-mini` for normalization**, `gpt-4o` reserved for intent classification + business-info Q&A. Pricing in `cost_logs` uses the correct model per call.
- **Embedding dim is 1536** (`text-embedding-3-small`). The historical 3072-dim `-large` embedding column was dropped in the Aug 2026 migration.
