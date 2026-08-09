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

### Ownership hierarchy — SIMPLIFIED FOR MVP (Aug 2026) ✅ CUSTOMER REMOVED

**Architecture (current, finalized):**

```
Admin  ─(seeded from .env)
  └── Page (Facebook shop) ─── single source of ownership
        ├── BusinessProfile    (address, delivery, payment, catalog summary)
        ├── PageAccount        (server tier, product slots, message balance)
        ├── ProductUpload[]    (validation + approval workflow)
        ├── Product[]          (live products with embeddings + costs)
        ├── CustomerProfile[]  (end-customer PSID on this page)
        │     └── Cart / Order
        └── ConversationSession[]  (per-(psid, page) recency + language + phase)
```

**Customer table removed (Aug 4, 2026):**
- ❌ `Customer` model deleted entirely
- ✅ Page now independent (no customer_id FK)
- ✅ All endpoints updated to work without Customer layer
- ✅ Admin manages Pages directly (no customer → pages chain)
- ✅ Costs remain per-Page (no change to tracking)

**Rationale:** Customer was overhead for MVP since each Page is self-contained. If multi-page merchant billing is needed later, can re-introduce as optional layer without disrupting current architecture.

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

**Purpose:** two distinct login flows for two actor types, each with its own JWT + Bearer scheme in `app/auth.py`.

| Actor | Endpoint | Token audience | Purpose |
|---|---|---|---|
| Admin | `POST /admin/login` | `type=admin` | Single operator — CRUD everything |
| Page operator | `POST /page/login` | `type=page` | Per-shop dashboard (products, orders, cache stats) |

### Done
- [x] Admin login (seeded from `.env` on every boot via `app/bootstrap.py`)
- [x] Page login (username is admin-supplied, password admin-supplied)
- [x] JWT bearer schemes for both (see `app/auth.py`)
- [x] Customer login removed (Aug 4, 2026) — not needed for MVP

### Pending
- [ ] Password reset flow for pages (admins can reset customer passwords already)
- [ ] Token refresh / rotation

### Optimizations pending
- None — this layer is small and stable.

---

## 3. Admin

**Purpose:** single-operator system. One admin row, seeded from `.env` on every startup, manages every Facebook page and its products.

### Data model
- `admins` table — one row, `email` + `password` hash from `ADMIN_EMAIL` / `ADMIN_PASSWORD`.

### Endpoints (done)
- `POST /admin/login` — issue JWT
- `GET /admin/me` — echo admin profile
- Page CRUD — `POST /admin/pages` (register new page), `POST /admin/pages/{pid}/meta` (connect Meta), `GET /admin/pages`, `GET /admin/pages/{pid}`, `DELETE /admin/pages/{pid}`
- Product upload review — `GET /admin/product-uploads/pending`, `GET /admin/product-uploads/{id}`, `POST /admin/product-uploads/{id}/approve`, `POST /admin/product-uploads/{id}/reject`
- Product management — `GET /admin/pages/{page_id}/products` (WITH costs), `GET /admin/pages/{page_id}/products/summary` (cost analytics)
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

## 4. Customer (Merchant) — REMOVED (Aug 4, 2026)

**Status:** ❌ Removed entirely from MVP

**Rationale:** Single Page as ownership unit is sufficient for current scope. Page directly owns all business data (products, orders, costs). If multi-page merchant billing needed later, can re-add without breaking Page/Admin architecture.

**What was removed:**
- `Customer` model + `customers` table
- `pages.customer_id` FK (Page now independent)
- Customer login endpoints (`POST /api/login`, `GET /api/dashboard`)
- All customer CRUD endpoints from admin
- `services_admin/customer_service.py`
- `repositories/customer_repo.py`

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

## 8. Product Upload Pipeline ✅ COMPLETE WORKFLOW (Aug 5, 2026)

**Purpose:** Page owner uploads products → Validates → Edits if needed → Submits → Admin reviews → Approves (triggers LLM) → Product lives + LLM enabled.

**Status (Aug 5, 2026):** Complete multi-step workflow implemented backend + frontend. Admin CSV upload disabled (deprecated). All submission statuses and approval workflow working end-to-end.

### Data model
- `product_uploads` — tracks product submissions through entire workflow with 7 status states. Includes validation errors, rejection reason, enrichment progress, 3 vectors, costs.
- `products` — final live products after admin approval + LLM enrichment + embedding + DB insertion. Searchable by customers.
- Costs tracked: LLM normalization (gpt-4o-mini) + 3x embeddings (text-embedding-3-small), logged to `cost_logs`.

### Workflow (7 states — Page Owner → Edit → Admin → Enrich → Live)

```
STATE 1: DRAFT
  └─ Action: POST /page/uploads
  └─ Page owner creates product (name + link required, rest optional)
  └─ Immediate validation: passes? is_valid=true; fails? is_valid=false + validation_errors[]
  └─ Product saved as draft (not submitted to admin yet)

STATE 2: DRAFT (with errors)
  └─ Action: PATCH /page/uploads/{id}
  └─ Page owner can edit and fix validation errors
  └─ Each edit re-validates immediately
  └─ Only drafts can be edited

STATE 3: SUBMITTED_FOR_REVIEW
  └─ Action: POST /page/uploads/{id}/submit-for-review (requires is_valid=true)
  └─ Page owner explicitly sends product for admin review
  └─ Admin list updates to show newly submitted products

STATE 4: UNDER_REVIEW
  └─ Action: GET /admin/product-uploads/{id}
  └─ Admin views submission details
  └─ Status changes from submitted_for_review → under_review automatically
  └─ Admin can now approve or reject

STATE 5A: APPROVED
  └─ Action: POST /admin/product-uploads/{id}/approve
  └─ Admin approves (requires is_valid=true)
  └─ Immediately triggers LLM enrichment:
     ├─ Normalize: LLM adds synonyms (Bangla/English/Banglish), use cases, keywords
     ├─ Embed: Generate 3 vectors (vec_identity, vec_semantic, vec_full)
     └─ Insert: Create Product row → becomes searchable

STATE 5B: REJECTED
  └─ Action: POST /admin/product-uploads/{id}/reject (requires rejection_reason)
  └─ Admin rejects with feedback
  └─ rejection_reason visible to page owner
  └─ Page owner sees why product was rejected and can edit + resubmit

STATE 6: ENRICHING
  └─ Status after approval while LLM processes
  └─ Costs logged: LLM normalization + 3x embeddings

STATE 7: LIVE
  └─ Product inserted to database + searchable by customers
  └─ LLM automatically activated for page after first product insertion
  └─ Both admin and page owner can view product (admin sees costs, owner doesn't)
```

### Endpoints (Complete)

**Page Owner:**
- `POST /page/uploads` — Create draft product
- `PATCH /page/uploads/{id}` — Edit draft/rejected product (re-validates)
- `POST /page/uploads/{id}/submit-for-review` — Explicit submission (draft/rejected → submitted)
- `GET /page/uploads` — List all submissions with status
- `GET /page/uploads/{id}` — Get details + validation errors or rejection reason
- `DELETE /page/uploads/{id}` — Delete draft/rejected only

**Admin:**
- `GET /admin/product-uploads/pending` — List submitted_for_review + under_review
- `GET /admin/product-uploads/{id}` — View details (changes status to under_review)
- `POST /admin/product-uploads/{id}/approve` — Approve (triggers enrichment + LLM activation)
- `POST /admin/product-uploads/{id}/reject` — Reject with reason (page owner can fix + resubmit)

**Disabled Endpoints (410 Gone):**
- `POST /admin/pages/{page_id}/products/upload` — Legacy CSV upload disabled (enforces new workflow)
- `GET /admin/upload-status/{job_id}` — Legacy job status disabled

### Done ✅
- [x] ProductUpload model: submission_status, rejection_reason fields added
- [x] 7-state workflow fully implemented
- [x] Validation: immediate + re-validates on edit
- [x] Edit flow: PATCH /page/uploads/{id} for draft/rejected products
- [x] Submit flow: explicit POST /submit-for-review (requires is_valid=true)
- [x] Rejection flow: admin rejects with reason, page owner can fix + resubmit
- [x] LLM activation: automatic after first product approved + inserted to DB
- [x] Admin CSV upload: disabled (410 Gone) — enforces page owner submission model
- [x] Backend workflow: fully featured end-to-end
- [x] Frontend UI: Unified Dashboard (role-aware rendering) — admin side shows pending review queue; page owner side shows upload form + submissions + live products
- [x] AdminProductUploadReview.jsx (admin review panel with approve/reject)
- [x] API functions: all endpoints wired (create, edit, submit, list, details, approve, reject, delete)
- [x] Status badges: showing draft/submitted/under_review/approved/rejected/enriching/live
- [x] Subscription menu items removed from admin + page owner sidebars

### Testing checklist ✅

1. **Page owner creates product:**
   - ✅ Submit minimal product (name + link only)
   - ✅ System validates immediately
   - ✅ Product saved as draft

2. **Page owner fixes validation errors:**
   - ✅ Edit draft to add missing fields
   - ✅ Re-validation happens automatically
   - ✅ Once all green, can submit for review

3. **Page owner submits for review:**
   - ✅ Click "Submit for Review" (enabled only when is_valid=true)
   - ✅ Status changes to submitted_for_review
   - ✅ Product appears in admin pending list

4. **Admin reviews:**
   - ✅ Admin views pending list
   - ✅ Click to view details
   - ✅ Status changes to under_review

5. **Admin approves:**
   - ✅ Click "Approve & Enrich"
   - ✅ LLM normalizes + embeds
   - ✅ Product inserted to DB
   - ✅ Page.llm_enabled set to true (first product)
   - ✅ Status changes to live

6. **Admin rejects:**
   - ✅ Click "Reject"
   - ✅ Enter rejection reason (required)
   - ✅ Product status changes to rejected
   - ✅ Page owner sees rejection reason on their panel
   - ✅ Page owner can edit + resubmit

### UI Enhancements (Aug 9, 2026)
- [x] **Simplified page owner UX**: Removed token count display from upload form. Users now only see character limit hints (e.g., "200 characters max"). Backend token validation remains internal only.
- [x] **Published Products section**: Added new tab in page owner panel showing live products in table format (Product Name, Category, Price, Stock, Status badge). Only displays products with `normalization_status="ok"`.
- [x] **Admin cost breakdown**: Enhanced admin review panel to display cost per product (USD/BDT) inline. Added bulk selection summary showing total cost across selected products (e.g., "Total Cost: $12.345 USD | ৳1234 BDT").

### Optimizations pending
- [ ] Async enrichment queue: Today enrichment is synchronous. For scale: return job_id immediately + progress endpoint (reuse UploadJob pattern).
- [ ] Duplicate detection: If product_name already exists, offer merge/update option instead of rejecting.
- [ ] Batch resubmission: Allow page owner to fix multiple rejected products + submit as batch.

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

## 11. Product Search ⇐ NEXT AFTER UPLOAD WORKS

**Purpose:** given an end-customer query, return the correct product. Four-layer cascade — escalate only when the cheaper layer misses.

**Status:** Ready to test once section 8 (product upload) is verified end-to-end.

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

### In Progress
- [ ] **End-to-end verification** against real seeded catalog (waiting for section 8 smoke test to complete)

### Pending
- [ ] Category-anchor group tuning (`_CATEGORY_ANCHOR_GROUPS` in messenger.py) — current groups are heuristic, need real-query feedback
- [ ] Search quality harness (prerequisite for tuning decisions)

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

## 13. Roadmap — Current Sprint (Aug 4, 2026)

**Phase 1 (NOW - THIS SPRINT):** Testable product upload UI + validation

1. ✅ **Section 8 validation layer** — DONE. Rules enforced, errors displayed.
2. ✅ **Section 8 approval workflow** — DONE. Backend endpoints ready.
3. 🔄 **Section 8 frontend** (IN PROGRESS NOW):
   - Page owner upload form (sparse data)
   - Page owner upload list (validation status)
   - Admin review panel (approve/reject)
   - Products list (admin with costs, page owner without)
4. ⏳ **Section 8 background task** — Wire enrichment after approval (comment out UI until ready)

**Phase 2 (AFTER UI DONE):** End-to-end testable

5. **Enrichment execution** — uncomment background task, test full flow
6. **Product search** — once products are live, build search UI
7. **Messenger integration** — wire up webhook

**Phase 3 (AFTER CORE WORKS):** Subscription + billing

8. **Section 6 auto-seed** the 12 SKU rows so fresh installs need zero manual admin setup.
9. **Section 7 purchase flow** — verify the billing pipeline works end-to-end.

**Phase 4 (QUALITY):** Search tuning

10. **Section 11 quality harness** — prerequisite for any search tuning.
11. **Section 11 weight tuning** — adjust based on harness feedback.

**Phase 5 (SCALE):** Performance

12. **Section 8 async reprocess** — background task for failed products.
13. Log rotation + monitoring.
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
