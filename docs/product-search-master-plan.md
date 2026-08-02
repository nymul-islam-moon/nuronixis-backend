# CueBee — Product Upload & Search Master Plan (v3)

**Goal in one line:** Page customer asks anything → we return the correct product with 100% accuracy. Nothing else matters.

**Business model in one line:** Acquire 100K merchants at a modest per-seat profit, not 10K merchants at a large per-seat profit.

**Non-negotiables:**
- AWS only. Start with **one EC2 box** (FastAPI + Postgres + Redis co-located). Graduate to RDS at ~100 merchants, ElastiCache at ~1,000. No S3. See section 2.1.
- OpenAI GPT only (no local LLM, no self-hosted embeddings)
- PostgreSQL as the single source of truth
- All LLM cost logged to `cost_logs` (USD + BDT side by side)
- Product upload is **one time per merchant lifecycle**
- **Embeddings ship from day one** — no "without-embeddings" version
- Text search only (no image search v1 or v2)
- Merchants upload catalog in **English only**
- Bot responses: simple pattern, jittered so no one can pattern-match the bot

---

## Current Status Snapshot — 2026-08-02

Grouped by area for a scannable read. Section 13 has the fully granular Phase 1 checklist.

### ✅ Working today (end-to-end, testable)

**Infrastructure + core**
- Docker Compose local dev stack (`pgvector/pgvector:pg16` + FastAPI + nginx + admin frontend)
- Admin auth (JWT, seeded from `.env` on every boot)
- Customers CRUD + Pages CRUD + Meta connection flow

**Messenger bot (search + reply)**
- Meta webhook end-to-end (inbound message → intent classify → search → reply)
- Semantic + FTS + hybrid retrieval with RRF fusion
- LLM listwise rerank + business ranking rule (S4.5)

**Three-SKU pricing catalogs** (section 11)
- `server_access_tiers`, `product_packs`, `message_packs` — full admin CRUD (backend endpoints + frontend pages, each with their own sidebar entry)
- Reference values for the 3 tiers + 4 product packs + 5 message packs live in section 11.8

**Page accounts + purchases** (section 12)
- `page_accounts` row per FB page tracks server tier + paid_until + product slots used/purchased + running message balance + catalog state
- `purchases` immutable audit log with a snapshot of what each purchase granted
- Admin "Page Accounts" page: dropdown → account state cards → cost summary → recent purchases → cost log → Failed Products panel → **Record Purchase** modal driven by the three catalogs
- Page-owner **My Account** dashboard at `/page/login` + `/page/dashboard`: separate auth token, no admin nav, shows server status pill, product slots remaining, messages remaining (red banner at 0, amber warning ≤ 500), tier + catalog + all-time cost cards, recent purchases, recent activity costs

**Enforcement rules** (section 12.3)
- **R1** server access must be active — webhook + upload guards
- **R2** product slot check at upload commit — insert-only counter, deletes never refund
- **R3** message balance hard cutoff at 0 — webhook decrements per message, sets `messages_depleted_at`
- **R4** message pack requires active server only (product prerequisite dropped 2026-08-02 so merchants can pre-buy the whole bundle)
- **R5** product pack requires active server
- **R6** message packs stack (no expiry per pack)
- **R9** cost_logs FK to pages

**Product upload — all six gates (G1-G6)** (section 3)
- G1 file parse, G2 column check, G3 row validation
- **G4 tiktoken pre-flight** — per-row token count, dynamic batch sizing (2 → shrink to 1), cost estimate row written to `cost_logs` BEFORE any LLM call, oversized rows routed to `failed_products` with **zero LLM spend**
- G5 per-row enrichment isolation — batch call failure shrinks to size 1; single-row failures go to `failed_products`
- G6 per-row storage gate — each Product insert commits individually; DB failures go to `failed_products`
- **Embedding pre-flight**: search_texts over the 8191-token embed cap are routed to `failed_products` without an embed call
- `failed_products` table with the raw CSV row preserved + reason + stage; admin review UI in the Page Accounts page (per-row Delete + Clear All)

**Observability**
- `cost_logs` per-operation row for every LLM/embedding call — enrichment (gpt-4o), product_embed (text-embedding-3-large), enrichment_estimate + embedding_estimate rows logged BEFORE spending so admin sees the projected cost even if the call fails
- Aggregate per-webhook-message cost row (0.051 BDT anchor from section 10)
- Admin per-page cost log + summary (BDT + USD + op count); page owner sees the same for their own page

### ⏳ Pending in Phase 1

- **R7 daily cron** — 90-day catalog auto-delete when messages depleted (state transitions coded; daily scheduler not yet wired into the asyncio loop in `main.py`)
- **R8 daily cron** — 30-day server grace then wipe + void packs (same — logic exists in `refresh_status`; cron not wired)
- **Fine-grained per-webhook LLM cost rows** — upload path already splits (enrichment, product_embed, estimates); webhook path still writes one aggregate 0.051 BDT row per message. Need per-call rows for intent classify, query embed, rerank, response format.
- **File-based structured logs** — `logs/costs/YYYY-MM-DD.jsonl` (daily rotate) + `logs/pages/{page_id}/customers/{psid}.jsonl` (per-customer, size-rotated). Nothing written yet; DB is currently the only surface.
- **Merchant admin Customers tab** with the required page dropdown (section 3.7). Auto-population on inbound message not yet implemented.
- **Failed Products retry-with-inline-edit** — currently admin can Delete or Clear All; a "fix the row and re-submit" flow is a follow-up.
- **Ship to production** (AWS EC2 single-box, section 2C)

### ⚠️ Reminders

- **Pricing is provisional.** SKU prices in section 11 are v1.0 for testing. Will be re-tuned after real-world AWS deployment reveals actual per-message OpenAI cost, infra share, and merchant behavior.
- **Server infrastructure cost is not yet in `cost_logs`.** Only per-call LLM/embed costs are logged today. Infra will roll up as a monthly line once we're on AWS.
- **Every schema change requires a DB reset.** Per the memory rule and project convention: no ALTER TABLE — drop the affected tables CASCADE and restart so `create_all` rebuilds them.

### 🛠️ Manual steps after every fresh install (`docker compose down -v` + `up`)

1. Admin logs in (credentials from `.env`)
2. Populate the three SKU catalogs using the reference values in section 11.8 (3 tiers + 4 product packs + 5 message packs = **12 rows total**)
3. Create customer + register page via the existing admin flows
4. Open **Page Accounts**, select the page, **Record Purchase** → server access → product pack → message pack (any order works after 2026-08-02)
5. Upload the merchant's CSV via the existing Pages page → Upload Products modal
6. Test as merchant: sign in at `/page/login` with the page username/password → dashboard shows live balances
7. Test as customer: send a Messenger message to the connected FB page → bot responds → `messages_remaining` decrements → new `cost_logs` row appears in admin

---

## 1. Executive Summary

```
[UPLOAD ONCE]                        [SEARCH FOREVER]
CSV/XLSX ──► validate ──► enrich ──► embed ──► DB
                                                │
customer msg ──► intent ──► FTS + pgvector ──► RRF ──► rerank ──► reply + "you may also like"
```

Three customer-facing search cases we must serve:

| Case | Example | Method |
|------|---------|--------|
| **A. Direct hit** | "red saree 500 taka" | Postgres FTS + column filters |
| **B. Similar-but-not-exact** | Asks "cotton saree", we only have "cotton kurti" | pgvector semantic search |
| **C. Vague / conversational** | "kichu sundor pore jai emon dekhao" | LLM intent classifier → structured query → A or B |

Every response ends with an LLM-based rerank of top-K candidates and a "you may also like" trio from the same pgvector layer.

---

## 2. Architecture — Two Stages (Local Dev First, AWS at Production)

We build and prove everything on Docker locally, then lift-and-shift to AWS when it is time to charge money. **The application code does not know which stage it is running in** — it reads `DATABASE_URL`, `REDIS_URL`, `OPENAI_API_KEY` from the environment, and that is all.

### 2A. Local Development (Docker Compose — no AWS)

Everything runs in containers on the developer's machine. No AWS account required to build or test the full pipeline end-to-end. We only need real OpenAI API access (there is no local substitute for GPT).

```
┌──────────────────────────────────────────────────────────┐
│  Developer laptop                                         │
│                                                           │
│  docker-compose.yml                                       │
│  ┌──────────────┐  ┌──────────────┐  ┌────────────────┐  │
│  │ api          │──│ postgres     │──│ redis          │  │
│  │ (FastAPI)    │  │ pgvector/    │  │ redis:7-alpine │  │
│  │ python:3.12  │  │ pgvector:pg16│  │                │  │
│  └──────┬───────┘  └──────────────┘  └────────────────┘  │
│         │                                                 │
│         └──► real OpenAI API (gpt-4o-mini,               │
│              text-embedding-3-small)                      │
└──────────────────────────────────────────────────────────┘
        ▲                                       ▲
        │ ngrok / cloudflared tunnel for        │ localhost:3000
        │ Meta webhook testing                  │ Next.js admin
```

**Container list:**

| Container | Image | Purpose | Port |
|-----------|-------|---------|------|
| `api` | `python:3.12-slim` (our Dockerfile) | FastAPI app + workers | 8000 |
| `postgres` | `pgvector/pgvector:pg16` | Postgres 16 with pgvector already installed | 5432 |
| `redis` | `redis:7-alpine` | Query cache | 6379 |
| `admin` (optional) | `node:20-alpine` | Next.js merchant admin UI | 3000 |

**Environment variables (`.env.local`, committed as `.env.example`):**
```
DATABASE_URL=postgresql://cuebee:cuebee@postgres:5432/cuebee
REDIS_URL=redis://redis:6379/0
OPENAI_API_KEY=sk-...          # real key, dev quota
USD_TO_BDT_RATE=120
APP_ENV=local
```

**What we can test locally end-to-end:**
- Full 6-gate upload pipeline (real OpenAI enrichment, real embeddings)
- pgvector FTS + vector search + RRF + LLM rerank
- `cost_logs` accumulation
- `page_accounts` + `purchases` enforcement (R1–R10)
- Recommender ("similar to X", session basket)
- Meta webhook — via `ngrok` or `cloudflared` tunnel pointing at `localhost:8000/webhook`

**What we CANNOT test locally (needs production):**
- Real-world latency to OpenAI from AWS region
- Multi-instance load
- Backups / point-in-time recovery
- Payment webhooks from bKash / Nagad (test with sandbox mode instead)

**Local data reset:** `docker-compose down -v` wipes postgres + redis volumes. Rebuild is one command. Do not attach persistent local state we would be sad to lose.

### 2B. Production (AWS)

Once code passes local, we deploy the **same containers** to AWS. Application code does not change — only env vars point at managed services.

```
┌───────────────────────────────────────────────────────────────┐
│  AWS                                                           │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────────┐     │
│  │ EC2          │──│ Postgres     │──│ OpenAI API       │     │
│  │ FastAPI      │  │ + pgvector   │  │ - gpt-4o-mini    │     │
│  │ Redis        │  │ - products   │  │ - embedding-3-sm │     │
│  │              │  │ - cost_logs  │  │                  │     │
│  └──────────────┘  └──────────────┘  └──────────────────┘     │
└───────────────────────────────────────────────────────────────┘
        ▲                                       ▲
        │ Meta webhook (page customer msgs)     │ Next.js merchant admin
```

No S3. Uploaded files are parsed straight into memory → validated → enriched → written to Postgres → the raw file is discarded. No cold-storage archive. If a merchant cancels at the cost-consent step (Gate G4), they simply re-upload — a 5 MB CSV is not worth a storage bill.

### 2C. Production infra ladder — add managed services only as we outgrow the box

We do NOT start with the full "managed everything" AWS stack. We add managed services only when co-located ones start hurting latency.

| Merchant count | Layout | Monthly infra | Per-merchant share |
|----------------|--------|---------------|---------------------|
| 0 – 100 | **Single EC2 t3.medium** running FastAPI + Postgres + Redis all together (same layout as local Docker) | ~3,600 BDT | ~40–120 BDT |
| 100 – 1,000 | EC2 t3.large + **RDS db.t3.small** (Postgres moves out); Redis still on EC2 | ~9,000 BDT | ~10–90 BDT |
| 1,000+ | EC2 fleet + RDS (right-sized) + **ElastiCache t4g.micro** (Redis moves out) | ~18,000+ BDT | ~15–20 BDT |

**Why co-locate at production MVP.** At 30 paying merchants, three separate managed services cost ~$60/month for stuff each merchant barely uses. One box costs $30 and does the same job with lower latency (no network hop). We only split when contention starts hurting latency — that is the actual trigger, not a headcount.

**RDS earns its keep at ~100 merchants** — managed backups, point-in-time recovery, one fewer thing to babysit.

**ElastiCache earns its keep at ~1,000 merchants** — before that, Redis on the same EC2 is plenty (query hashes, 1-hour TTL, a few MB per merchant).

**The lift from local to production is a config swap, not a rewrite.** Same Dockerfile, same code paths, different `DATABASE_URL` / `REDIS_URL` values.

**Cost anchor for the plan math:** use **~150 BDT/merchant/month** for infra as a conservative average across all three production phases.

---

## 3. Product File — Global Upload Contract

This is the **single canonical schema** every merchant uploads against. If a merchant's file doesn't match, we normalize it or reject it — we do not add per-merchant column mappers.

### 3.1 Accepted formats

- `.csv` (UTF-8; auto-detect BOM, Windows-1252, and convert)
- `.xlsx` (first sheet only)
- `.json` (array of objects at root)

### 3.2 Column schema — FINAL, FIXED

This is the locked list. No merchant-facing changes without a product decision.

| Column | Required? | Type | Constraints | Notes |
|--------|-----------|------|-------------|-------|
| `product_name` | ✅ Required | string | 3–200 chars, trimmed, no control chars | English text (locked) |
| `price` | ✅ Required | number | > 0, ≤ 10,000,000 BDT | Currency = BDT, decimals allowed |
| `description` | Optional | string | 0–2000 chars | Fed to enrichment |
| `category` | Optional | string | 0–100 chars | Normalized to `snake_case` |
| `subcategory` | Optional | string | 0–100 chars | Same normalization |
| `brand` | Optional | string | 0–100 chars | |
| `sku` | Optional | string | 1–64 chars, unique per merchant | Auto-generated if missing |
| `post_url` | Optional | URL | `http://` or `https://` only, must be a `facebook.com` post URL | Link to the merchant's Facebook post showcasing this product; bot includes it in the reply so the customer can see the original imagery, comments, and engage without us hosting any image ourselves |
| `discount_price` | Optional | number | > 0 and < `price` | |
| `size` | Optional | string | free text | Fed to enrichment `attributes` |
| `color` | Optional | string | free text | Fed to enrichment `attributes` |
| `gender` | Optional | enum | `male` / `female` / `unisex` / `kids` | Case-insensitive |
| `tags_seed` | Optional | string | comma-separated | Merchant hints — merged into LLM tags |

**Explicitly removed (do not accept):**
- `stock` — not tracked; merchants don't reliably keep it fresh, we do not want customers seeing "out of stock" from stale data. Availability is inferred from the merchant themselves replying to the customer once the bot hands off.
- `image_url` — replaced by `post_url`. We do not host or link to raw images. The Facebook post already has the image, and linking to the post pulls the customer back to the merchant's page (better engagement + no image-hosting bill).

**Unknown columns:** ignored silently, not rejected. Merchant can keep whatever ERP columns they want.

**Column-name normalization:** lowercase, strip whitespace, replace spaces/hyphens with `_`. So `"Product Name"` and `"product-name"` both become `product_name`.

### 3.3 Six validation gates (all must pass — no shortcuts)

#### Gate G1 — File-level (before parsing any row)
- Extension in {csv, xlsx, json}
- Size ≤ 5 MB
- File not empty, opens cleanly (valid encoding, valid workbook, valid JSON)
- Row count `1 ≤ n ≤ tier_ceiling` (100 / 500 / 1000 depending on tier)
- Header row present, contains both required columns

**Failure:** reject the whole upload, one error message to merchant.

#### Gate G2 — Column-level (after parsing header)
- Required columns present
- Column names normalized (silent)
- Detect duplicate column names → reject
- Detect all-null required columns → reject

**Failure:** reject the whole upload with the missing/broken column named.

#### Gate G3 — Row-level (per-row, in-memory)
- `product_name`: not empty after trim, no control chars, length in range
- `price`: parses as number > 0, ≤ ceiling
- `discount_price` < `price` if both present
- `post_url`: valid URL scheme (`http`/`https` only) AND host matches `facebook.com` or `fb.com` or `m.facebook.com`
- `gender`: value in enum if present
- Duplicate `sku` within the same file → reject the second occurrence
- Duplicate `product_name` + `price` within the file → warning, keep first, drop rest
- Duplicate against existing DB rows for this merchant → skip with `reason=already_exists`

**Failure:** row-level only — bad rows go into a rejection report; good rows continue.

#### Gate G4 — Cost pre-estimate + merchant consent (before any LLM spend)
- `tiktoken` count of input + expected output for every good row
- Multiply by rate cards → show *"Enriching N products will cost approximately X BDT (one time). Proceed?"*
- Wait for merchant Confirm click. Cancel → nothing is spent.

**Failure:** merchant cancels → upload state discarded. No file archived; if the merchant wants to try again they re-upload (a 5 MB CSV takes 2 seconds).

#### Gate G5 — Enrichment quality gate (per batch of 2)
- LLM response must be valid JSON matching our schema
- `tags[]` count between 3 and 20
- `use_cases[]` count between 1 and 10
- `attributes` is an object
- `search_text` between 20 and 2000 chars
- Retry once on structural failure; on second failure move to `failed_products` (section 3.6) with `reason_code='invalid_llm_json'` — merchant sees it in the admin panel and can Edit-and-retry

**Failure:** per-row; batch failure ≠ upload failure.

#### Gate G6 — Embedding + storage gate (per batch of 32)
- Embedding vector dimension = 1536 (fail-fast dim check)
- Vector contains no NaN / Inf
- All required product fields still populated
- Transaction commits **the whole batch atomically** — no partial rows

**Failure:** retry batch once; on second failure mark rows `embedding_status='failed'` (still keyword-searchable, just not semantic).

### 3.4 Full pipeline diagram

```
merchant CSV upload
        │
        ▼
┌───────────────────────────────┐
│ G1 File gate                  │  reject → merchant retries
└──────────────┬────────────────┘
               ▼
┌───────────────────────────────┐
│ Parse + normalize columns     │
└──────────────┬────────────────┘
               ▼
┌───────────────────────────────┐
│ G2 Column gate                │  reject → error msg
└──────────────┬────────────────┘
               ▼
┌───────────────────────────────┐
│ G3 Row gate (drop bad rows)   │  → row rejection report
└──────────────┬────────────────┘
               ▼
┌───────────────────────────────┐
│ G4 Cost estimate + confirm    │  merchant cancels → stop
└──────────────┬────────────────┘
               ▼  dynamic batching via tiktoken
┌───────────────────────────────┐
│ Tiktoken pre-flight check     │
│ pack safely up to 2 products  │
│ → shrink to 1 if too big      │
│ → skip to failed_products     │
│   if a single product blows   │
│   the model's token budget    │
└──────────────┬────────────────┘
               ▼
┌───────────────────────────────┐
│ LLM enrichment (gpt-4o-mini)  │
│ Tenacity retry on OpenAI err  │
│ G5 quality gate               │  bad → failed_products
└──────────────┬────────────────┘
               ▼  batches of 32
┌───────────────────────────────┐
│ Tiktoken pre-flight check     │
│ each search_text ≤ 7000 toks  │
│ → truncate at 7000 if over    │
│ → skip to failed_products     │
│   if truncation is unsafe     │
└──────────────┬────────────────┘
               ▼
┌───────────────────────────────┐
│ Embedding (text-embed-3-small)│
│ G6 dimension + storage gate   │  bad → failed_products
└──────────────┬────────────────┘
               ▼  atomic commit per batch
┌───────────────────────────────┐
│ Postgres products table       │
│ + pgvector HNSW index update  │
│ + cost_logs entries           │
└──────────────┬────────────────┘
               ▼
┌───────────────────────────────┐
│ Merchant receipt: N accepted, │
│ M rejected, T tokens, X BDT   │
└───────────────────────────────┘
```

### 3.5 `products` table (final DB shape)

```sql
CREATE TABLE products (
    id              BIGSERIAL PRIMARY KEY,
    merchant_id     BIGINT NOT NULL REFERENCES merchants(id) ON DELETE CASCADE,
    sku             TEXT,                          -- unique per merchant, auto if missing
    product_name    TEXT NOT NULL,
    description     TEXT,
    price           NUMERIC(12,2) NOT NULL,
    discount_price  NUMERIC(12,2),
    category        TEXT,
    subcategory     TEXT,
    brand           TEXT,
    post_url        TEXT,                          -- Facebook post URL
    size            TEXT,
    color           TEXT,
    gender          TEXT,

    -- enrichment output
    tags            TEXT[],                        -- English + Bangla + Banglish
    use_cases       TEXT[],
    attributes      JSONB,
    search_text     TEXT,                          -- feeds FTS and embedding

    -- search infrastructure
    tsv             TSVECTOR
                    GENERATED ALWAYS AS (
                      setweight(to_tsvector('simple', coalesce(product_name,'')), 'A') ||
                      setweight(to_tsvector('simple', array_to_string(coalesce(tags,'{}'), ' ')), 'B') ||
                      setweight(to_tsvector('simple', coalesce(search_text,'')), 'C') ||
                      setweight(to_tsvector('simple', coalesce(description,'')), 'D')
                    ) STORED,
    embedding       VECTOR(1536),
    embedding_status TEXT DEFAULT 'pending',       -- pending | ok | failed

    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    UNIQUE (merchant_id, sku)
);

CREATE INDEX products_tsv_idx        ON products USING GIN (tsv);
CREATE INDEX products_embedding_idx  ON products USING hnsw (embedding vector_cosine_ops)
                                     WITH (m=16, ef_construction=64);
CREATE INDEX products_merchant_idx   ON products (merchant_id);
CREATE INDEX products_price_idx      ON products (merchant_id, price);
```

### 3.6 `failed_products` table (nothing is ever silently lost)

Anything that survives row validation but dies later in the pipeline (enrichment, embedding, or storage) lands here — never in a log-only place the merchant cannot see. The merchant admin panel exposes this table per page so the merchant can fix the offending row and re-upload it (or discard it).

```sql
CREATE TABLE failed_products (
    id                BIGSERIAL PRIMARY KEY,
    merchant_id       BIGINT NOT NULL REFERENCES merchants(id) ON DELETE CASCADE,
    page_id           TEXT NOT NULL,
    page_account_id   BIGINT NOT NULL REFERENCES page_accounts(id),
    upload_batch_id   UUID NOT NULL,                -- correlates all failures from one upload

    raw_row           JSONB NOT NULL,               -- the original CSV row exactly as parsed
    normalized_row    JSONB,                        -- after column normalization (nullable)

    stage             TEXT NOT NULL,                -- 'enrichment' | 'embedding' | 'storage'
    reason_code       TEXT NOT NULL,                -- oversized_input | invalid_llm_json
                                                    -- | llm_error_after_retries | dim_mismatch
                                                    -- | truncation_unsafe | db_constraint
    reason_detail     TEXT,                         -- human-readable, safe to show merchant
    attempts          INT NOT NULL DEFAULT 1,

    resolved          BOOLEAN NOT NULL DEFAULT false,   -- merchant clicked "fix" or "discard"
    resolution_action TEXT,                         -- 'reuploaded' | 'discarded' | 'edited_inline'

    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX failed_products_page_active
    ON failed_products (page_id, created_at DESC)
    WHERE resolved = false;
CREATE INDEX failed_products_batch ON failed_products (upload_batch_id);
```

**Retry flow the merchant sees:**
1. Admin panel shows *"12 products failed to upload — click to review."*
2. Each row displays: raw values (as merchant uploaded), the specific reason (e.g. *"Description too long — 12,340 tokens; max supported is 7,000"*), and two buttons: **Edit & retry** / **Discard**.
3. **Edit & retry** opens the row inline, merchant fixes it (e.g. shortens description), clicks Save → the single row goes through the exact same 6 gates + tiktoken guards, this time hopefully passing.
4. **Discard** marks the row resolved with `resolution_action='discarded'` — it will not nag the merchant again.

Merchants NEVER see the raw error stack. They see the reason in plain language, mapped from `reason_code`.

### 3.7 `customers` table (auto-populated on every first message)

Every unique person who messages a page becomes a row in `customers` — automatically, on their first inbound message. Merchants see their customer list in the page dashboard (filtered by page dropdown, always required-select). Merchants NEVER see customers from other pages.

```sql
CREATE TABLE customers (
    id                BIGSERIAL PRIMARY KEY,
    merchant_id       BIGINT NOT NULL REFERENCES merchants(id) ON DELETE CASCADE,
    page_id           TEXT NOT NULL,
    page_account_id   BIGINT NOT NULL REFERENCES page_accounts(id),

    -- from Meta
    psid              TEXT NOT NULL,        -- Page-Scoped ID (Meta's per-page user id)
    first_name        TEXT,                 -- fetched from Graph API on first message
    last_name         TEXT,
    profile_pic_url   TEXT,
    locale            TEXT,                 -- Meta's locale field
    detected_language TEXT,                 -- 'bn' | 'en' | 'banglish' (from message history)

    -- engagement
    first_seen_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    message_count     INT NOT NULL DEFAULT 0,
    last_message_text TEXT,                 -- preview shown in admin list
    last_intent       TEXT,                 -- from S1 intent classifier

    -- merchant-side labels
    tags              TEXT[],               -- merchant can tag "vip", "cold_lead", "returning"
    notes             TEXT,                 -- merchant's private notes about this customer

    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    UNIQUE (page_id, psid)
);

CREATE INDEX customers_page_recent   ON customers (page_id, last_seen_at DESC);
CREATE INDEX customers_merchant      ON customers (merchant_id);
```

**Upsert on every inbound message:**
```sql
INSERT INTO customers (merchant_id, page_id, page_account_id, psid, first_name, ...)
VALUES (...)
ON CONFLICT (page_id, psid) DO UPDATE
SET last_seen_at = NOW(),
    message_count = customers.message_count + 1,
    last_message_text = EXCLUDED.last_message_text,
    last_intent = EXCLUDED.last_intent,
    updated_at = NOW();
```

**Admin dashboard "Customers" tab:**
1. **Page dropdown is required** — merchant with 3 pages must pick one; no cross-page view (privacy + UX clarity).
2. Table columns: profile pic, name, first seen, last seen, message count, last message preview, last intent, tags.
3. Filters: last active in {24h, 7d, 30d, all}, message count range, tag filter.
4. Click a customer row → opens the full conversation history (reads from the per-customer log file — section 3.8).
5. Merchant can add/edit tags and private notes on any customer.

**Retention:** customer rows are kept as long as the page is active. When a page_account hits the 90-day catalog-delete point (Rule R7) or the 30-day server-lapse point (Rule R8), customers for that page are hard-deleted too.

### 3.8 File-based Structured Logging (`logs/` directory)

Two logging surfaces run in parallel with the DB:

- **DB tables** (`cost_logs`, `customers`, `products`) are the source of truth for **aggregation and admin dashboards** — they answer "how much did this merchant spend last month?" in one SQL query.
- **File logs** in JSON Lines format are the source of truth for **audit, replay, and debugging** — they answer "what did this specific customer ask, exactly, and what did we reply?" without pulling half the database into memory.

We keep both. Each answers a different question cheaply.

#### 3.8.1 Directory layout

```
logs/
├── costs/
│   └── YYYY-MM-DD.jsonl              # one file per day, ALL cost events across all pages
│                                     # example: costs/2026-08-02.jsonl
│
└── pages/
    └── {page_id}/
        ├── customers/
        │   └── {psid}.jsonl          # ONE FILE PER CUSTOMER, all messages ever exchanged
        │                             # example: pages/1234/customers/9876543210.jsonl
        │
        └── system.jsonl              # page-level events: plan bind, upload done, throttle triggered
```

**"10 customers means 10 log files"** — exactly as you asked. One append-only JSONL file per customer per page. Grep-able with a one-liner:
```
grep -h "red saree" logs/pages/1234/customers/*.jsonl | jq .
```

#### 3.8.2 Log entry formats

**Cost log entry** (`logs/costs/YYYY-MM-DD.jsonl`, one line per LLM call):
```json
{
  "ts": "2026-08-02T14:00:00.412Z",
  "merchant_id": 1,
  "page_id": "1234567890",
  "page_account_id": 42,
  "operation": "rerank",
  "reason": "product_search reranking",
  "trigger_id": "msg_abc123",
  "endpoint": "/webhook",
  "model": "gpt-4o-mini",
  "tokens_in": 350,
  "tokens_out": 50,
  "cost_usd": 0.00021,
  "cost_bdt": 0.0252,
  "latency_ms": 412,
  "status": "success"
}
```

**Customer message log entry** (`logs/pages/{page_id}/customers/{psid}.jsonl`, one line per direction of message):
```json
// inbound
{"ts":"2026-08-02T14:00:00.000Z","direction":"in","text":"red saree under 500","intent":"product_search","language":"bn"}

// outbound
{"ts":"2026-08-02T14:00:02.100Z","direction":"out","text":"Apnar jonno...","products_shown":[123,456,789],"top1_confidence":0.83,"latency_ms":2100,"cost_bdt":0.073,"cost_breakdown":{"intent":0.014,"rerank":0.024,"format":0.035}}
```

Each entry stands alone (self-describing timestamp + fields). No cross-line dependencies — safe to grep, tail, or split without corrupting meaning.

#### 3.8.3 Rotation and retention (unbounded logs = disk full = outage)

| Log type | Rotation trigger | Retention on disk | Then |
|----------|------------------|---------------------|-------|
| `costs/*.jsonl` | New file daily at 00:00 UTC | 90 days uncompressed | Older → gzipped, kept 1 year, then deleted |
| `pages/{page_id}/customers/{psid}.jsonl` | Size cap: 10 MB per file | 3 rollovers kept (`.jsonl`, `.jsonl.1`, `.jsonl.2.gz`) | Oldest gzipped, then deleted at rollover 4 |
| `pages/{page_id}/system.jsonl` | Size cap: 10 MB | Same as customer logs | Same |

Python `logging.handlers.RotatingFileHandler` handles size-based rotation; a small `TimedRotatingFileHandler` handles the daily cost split. Both are standard library — no new dependency.

#### 3.8.4 Privacy and safety rules

- `logs/` is **gitignored globally** (extend the existing rule for `logs/messages.jsonl`)
- Files created with `chmod 640` — readable by app + admin, not world
- On plan expiry hard-delete (Rule R6 day 90), `logs/pages/{page_id}/` is `rm -rf`'d in the same transaction
- Log content is NEVER sent to any third-party service (no external log shipper on MVP)
- Cost log entries include no message content — safe to ship to an analytics warehouse later
- Customer message logs contain PII; treat as sensitive data at every access point

#### 3.8.5 What NOT to log to files

- Product enrichment prompts and responses — too big, low replay value, already in DB via `cost_logs.request_payload_sample` (500-char truncation)
- Query embeddings — 1536 floats per query would explode the log size
- Rerank raw responses — the reordered IDs are enough; full JSON is not
- Internal exception stack traces — those go to the ordinary app log (`logs/app.log`), separate rotation, not customer-scoped

---

## 4. Upload Pipeline Phases (the 6 gates in code shape)

### Phase U1 — File Gate (Gate G1)
Extension, size, row count, encoding, parseability. No cost.

### Phase U2 — Row Validation (Gates G2 + G3)
Column normalization, per-row rules, duplicate detection (in-file and vs DB). No cost.

### Phase U3 — Token Estimate + Consent (Gate G4)
`tiktoken` pre-count, merchant confirm dialog. No cost until confirmed.

### Phase U4 — LLM Enrichment (Gate G5) + Tiktoken Pre-Flight

- Model: **gpt-4o-mini** (128K input context, 16K output cap; structured JSON reliable)
- **Default batch size = 2 products per call. Dynamic — not hardcoded.**
- Output per product:
  - `tags[]` — 5–10 keywords in English + Bangla + Banglish variants
  - `use_cases[]` — 2–5 phrases (e.g. "gift for sister", "office wear", "chele der jonno")
  - `attributes{}` — color, size, material, occasion, gender
  - `search_text` — one dense string for FTS + embedding
- Tenacity retry on `RateLimitError` / `InternalServerError` (pattern from maira-api)
- Every call logged to `cost_logs` immediately
- Incremental commit per batch

**Tiktoken pre-flight (mandatory before every LLM call):**

The safety budget per call (with a healthy margin):
```
MAX_INPUT_BUDGET  = 8,000 tokens   # well under gpt-4o-mini's 128K
MAX_OUTPUT_BUDGET = 3,000 tokens   # well under 16K output cap
RESERVED_PER_PRODUCT_OUTPUT = 800  # tags + use_cases + attributes + search_text
SYSTEM_PROMPT_TOKENS = 500         # measured at boot from the actual prompt
```

Batch-packing algorithm:
```python
def pack_enrichment_batch(products, max_batch=2):
    batch, in_tokens, out_tokens = [], SYSTEM_PROMPT_TOKENS, 0
    for p in products:
        p_in  = count_tokens(build_product_prompt(p))
        p_out = RESERVED_PER_PRODUCT_OUTPUT
        if len(batch) >= max_batch:                       break
        if in_tokens + p_in  > MAX_INPUT_BUDGET:          break
        if out_tokens + p_out > MAX_OUTPUT_BUDGET:        break
        batch.append(p); in_tokens += p_in; out_tokens += p_out
    return batch
```

**What happens when 2 does not fit:**
- Packing produces a batch of 1 automatically (falls through to the next iteration for the second product).
- If a **single** product's `p_in` already exceeds `MAX_INPUT_BUDGET` (e.g. a merchant pasted a 20K-token wall-of-text description), the row is skipped and inserted into `failed_products` with `reason_code='oversized_input'`, `reason_detail="Description is too long (X tokens). Please shorten to under 7,000 tokens and retry."`

**Retries at the enrichment call site:**
- Retry 1: same batch, same prompt (transient error)
- Retry 2: split the batch in half (defensive against a subtle prompt-side truncation) — for a batch of 2 this becomes two batches of 1
- If both retries fail on a single-product batch → `failed_products` with `reason_code='llm_error_after_retries'`

**No product is ever silently dropped.** Either it lands in `products` with valid enrichment, or it lands in `failed_products` visible to the merchant.

### Phase U5 — Embedding (Gate G6) + Tiktoken Pre-Flight

- Model: **text-embedding-3-small** (1536 dims, **8,191 tokens max per input string**)
- Default batch size = 32 per API call (embedding API is deterministic — larger batches are safe)

**Tiktoken pre-flight (mandatory before every embedding call):**

```
EMBEDDING_SAFE_LIMIT = 7,000 tokens   # 1,191-token safety margin below 8,191
```

For each product's `search_text`:
```python
for p in batch:
    n = count_tokens(p.search_text)
    if n <= EMBEDDING_SAFE_LIMIT:
        continue
    # try safe truncation
    truncated = truncate_to_tokens(p.search_text, EMBEDDING_SAFE_LIMIT)
    if is_truncation_safe(truncated, p):        # keeps product_name + tags intact
        p.search_text = truncated
    else:
        move_to_failed(p, reason='truncation_unsafe',
                       detail="Enriched text is too long to embed and cannot be "
                              "safely shortened without losing product identity. "
                              "Please shorten the description and re-upload.")
```

**"Safe truncation" test:** the first 200 tokens of `search_text` are always `product_name` + top tags (we build it that way in Phase U4). Truncation is safe as long as those 200 tokens are preserved and at least 50% of the tags survive. Otherwise the shortened embedding would represent a different product and hurt search recall — better to reject cleanly.

**On dimension mismatch / NaN in response:** retry the batch once, then split in half. If a single-item batch still fails, that product goes to `failed_products` with `reason_code='dim_mismatch'`.

**No product is ever silently dropped.** Same guarantee as Phase U4.

### Phase U6 — Receipt
Per-upload summary: accepted / rejected / total tokens / total BDT.

---

## 5. Search Pipeline (every customer message)

### S0 — Customer Upsert + Inbound Log (0 BDT, ~5 ms)

Before any LLM call, the inbound message triggers two side-effects:
1. **`customers` upsert** (section 3.7) — first message ever from this PSID creates the row (with a Graph API name fetch, one-time); subsequent messages just bump `last_seen_at`, `message_count`, `last_message_text`, `last_intent`.
2. **Append to file log** — one JSONL line to `logs/pages/{page_id}/customers/{psid}.jsonl` with the inbound text, timestamp, and (once S1 runs) the classified intent.

### S1 — Intent Classify (one small gpt-4o-mini call)
Returns strict JSON:
```json
{"intent":"product_search","query":"...","filters":{"price_max":500}}
```
Cost: ~250 in / ~80 out ≈ **0.012 BDT per message**. Logged to both `cost_logs` (DB) and `logs/costs/YYYY-MM-DD.jsonl`.

### S2 — Route by Intent

| Intent | Action |
|--------|--------|
| `greeting` | Varied canned response (see section 9), 0 BDT |
| `off_topic` | Varied polite redirect, 0 BDT |
| `product_search` | → S3 |
| `product_info` | Fetch by ID, format response |
| `order_intent` | Route to order handler (out of scope) |

### S3 — Hybrid Retrieval

```
1. Postgres FTS + column filters → top 20 candidates (0 BDT)
2. pgvector cosine on query embedding → top 20 (~0.0001 BDT tiny embed)
3. UNION → dedupe → merged pool of up to 30
4. Reciprocal Rank Fusion (RRF): score(d) = Σ 1/(60+rank_i)
5. Top 10 by fused rank → to reranker
```

**Why RRF:** parameter-free, robust to different score scales, empirically beats weighted sum in IR literature.

### S4 — LLM Listwise Rerank (the accuracy multiplier)

Send query + compact JSON of 10 candidates (id, name, tags, price, ~30 tokens each) to **gpt-4o-mini**, get ordered IDs back.
- ~350 in / ~50 out → **~0.024 BDT per message**
- Latency ~400 ms
- ~10× cheaper than Cohere Rerank at our scale (would be ~720 BDT/merchant/month otherwise)

### S4.5 — Business Ranking Rule (relevance → price DESC inside top 5)

The reranker gives us 10 candidates ordered by *how well they match the customer's query*. We now apply a two-step business rule on top:

```
1. Take the TOP 5 from the reranker (highest-relevance / best-selling proxy)
2. INSIDE those 5, sort by price DESCENDING (highest price first)
3. Return this reordered list to the customer
```

**Why:** the top 5 are all relevant enough that the customer would consider any of them. Showing the higher-priced items first maximises merchant margin per sale without ever showing an irrelevant product. It also naturally puts the "premium" version of similar products at the top — a real merchant behaviour, not a bot behaviour.

**"Best selling" today vs later:** we don't have order history on day one, so "best selling" is currently the reranker's relevance score itself (relevance is the strongest available proxy). Once we start capturing orders in Phase 3, we blend in a lightweight `sales_rank` per product:

```
top5_score = 0.7 * reranker_score + 0.3 * normalized_sales_rank   # v2
```

Anything outside the top 5 (positions 6–10) is discarded from the reply and rolled into the "you might also like" recommender at S7 — nothing is wasted.

Zero extra LLM cost. Pure sort in Python, adds < 1 ms.

### S5 — Confidence Gate

| Top-1 rerank score | Action |
|---|---|
| ≥ 0.7 | "here's what you want" |
| 0.4–0.7 | "closest matches we have" |
| < 0.4 | "we don't have this, but you might like…" (still show top 3) |

Never a "we have nothing" — always something to buy.

### S6 — Response Formatting + Outbound Log
gpt-4o-mini phrases the reply in the customer's language using a randomized template (see section 9). ~0.05 BDT/response. After the reply is sent to Messenger, append one outbound JSONL line to `logs/pages/{page_id}/customers/{psid}.jsonl` with the exact reply text, product IDs shown, top-1 confidence, latency, and total per-message cost breakdown.

### S7 — "You Might Also Like" (Recommender)
One pgvector cosine query against the top product's embedding → top 3 nearest (excluding shown products). **0 BDT, ~5 ms.**

### S8 — Redis Cache (co-located on EC2 at MVP, ElastiCache at scale)
Cache key: `hash(merchant_id + normalized_query)`, TTL 1 hour. ~30% of queries repeat → 30% cost saved. See section 2.1 for when Redis graduates from the EC2 box to ElastiCache.

---

## 6. Recommender (Free Upsell on Every Reply)

Two modes, both using the pgvector layer already built for search:

1. **Similar to X** — after S5 picks the top product, run one cosine query on its embedding → attach top 3 as "you may also like"
2. **Session basket** — if customer viewed ≥ 2 products in current chat, average those embeddings, recommend nearest neighbors excluding those seen

Both are 5 lines of code, 0 tokens, ~5 ms.

**Skipped from maira** (over-engineered for 100–1000 products):
- Redis-graph SIMILAR edges → direct pgvector is faster
- Elasticsearch `p_associations` → nightly SQL job into `related_ids[]` is enough
- LLM questionnaire → our intent classifier already IS a conversational questionnaire
- Behavioral positive − negative vector personalization → needs data we don't have on day 1

---

## 7. Embedding Model Locked

**`text-embedding-3-small` (1536 dims). Final.**

| Model | Dims | $/1M tokens | MTEB | Verdict |
|-------|------|-------------|------|---------|
| text-embedding-3-small | 1536 | $0.02 | 62.3 | ✅ Use |
| text-embedding-3-large | 3072 | $0.13 | 64.6 | 6.5× cost, +2.3 pts — no |
| text-embedding-3-large @ 1024 | 1024 | $0.13 | 63.1 | Large cost, worse than small — no |

Reranker at S4 covers the small quality gap. 1536 fits pgvector HNSW cleanly. Same dim maira ended up on after their migration.

---

## 8. `cost_logs` (day-one non-negotiable)

```sql
CREATE TABLE cost_logs (
    id              BIGSERIAL PRIMARY KEY,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    merchant_id     BIGINT NOT NULL REFERENCES merchants(id),
    page_id         TEXT NOT NULL,               -- FB page ID (multi-page merchants)
    page_account_id BIGINT NOT NULL REFERENCES page_accounts(id),

    endpoint        TEXT NOT NULL,       -- "/upload/enrich", "/webhook/message"
    operation       TEXT NOT NULL,       -- enrichment | intent_classify | query_embed
                                         -- | rerank | response_format | product_embed
    reason          TEXT,
    trigger_id      TEXT,                -- product_id | message_id | upload_batch_id

    model           TEXT NOT NULL,
    input_tokens    INT NOT NULL,
    output_tokens   INT NOT NULL DEFAULT 0,
    total_tokens    INT NOT NULL,

    cost_usd        NUMERIC(12,8) NOT NULL,
    cost_bdt        NUMERIC(12,4) NOT NULL,   -- computed at usd_to_bdt rate from settings

    status          TEXT NOT NULL,       -- success | retry | failed
    latency_ms      INT,
    error_message   TEXT,

    request_payload_sample  TEXT,        -- first 500 chars
    response_payload_sample TEXT
);

CREATE INDEX ON cost_logs (merchant_id, created_at DESC);
CREATE INDEX ON cost_logs (page_id, created_at DESC);
CREATE INDEX ON cost_logs (page_account_id, created_at DESC);
CREATE INDEX ON cost_logs (operation, created_at DESC);
```

**Admin dashboard views:**
- Per-merchant monthly cost (BDT + USD)
- **Per-page monthly cost + P&L** (a merchant with 3 pages sees 3 separate P&L rows)
- Cost per operation (pie: enrichment, intent, rerank, format, embed)
- Daily cost trend line
- Top 10 costliest pages → fair-use throttle candidates
- Profit margin per page_account (revenue − logged cost − infra share)
- **Customers tab (section 3.7)** — page dropdown required, then list of customers for that page with last-seen, message-count, last-message preview, tags. Click a row to view the full JSONL conversation history from `logs/pages/{page_id}/customers/{psid}.jsonl`.

---

## 9. Response Variation (Q7 — "smart, not pattern-detectable")

**Layer 1 — Template pool.** For each response intent (`match_found`, `low_confidence`, `not_found`, `greeting`, `off_topic`) maintain 5–8 phrasings in Bangla, English, Banglish. Random selection.

**Layer 2 — LLM micro-rephrase.** The response-formatting call is instructed: *"Rephrase in a slightly different way each time. Vary sentence order, adjectives, greeting. Never repeat exact wording."* Template gives the skeleton, LLM adds jitter.

**Layer 3 — Personalization tokens.** Detect customer's language style (formal/informal), reference their query verbatim ("apni je 'red saree' khujchhilen…"), randomize order of tied-score products.

**Hard rule:** the LLM may not invent product facts. Product name / price / availability are injected as fixed tokens; we validate the exact price string appears in the response before sending.

Cost of Layer 2 is already inside the ~0.05 BDT/message response-formatting line.

---

## 10. Cost Model — Per-Message Unit Economics

**Anchor per-message cost** (with reranker + embeddings + response formatting):

| Line item | BDT per message |
|-----------|-----------------|
| Intent classify | 0.014 |
| Query embed | 0.0001 |
| Rerank (top-10) | 0.024 |
| Response format (70% of msgs need it) | 0.035 |
| **Total per message** | **~0.073 BDT** |

With 30% Redis cache hit rate: **~0.051 BDT per effective message**.

**One-time enrichment (amortized 12 months):**
- 100 products → ~10 BDT one-time → **0.8 BDT/month**
- 500 products → ~50 BDT one-time → **4 BDT/month**
- 1000 products → ~100 BDT one-time → **9 BDT/month**

**AWS infra share:** ~150 BDT/merchant/month at 30–50 merchants per EC2 instance.

These three lines let us cost out any tier in seconds:
```
monthly_cost ≈ (0.051 × messages_used) + amortized_enrichment + infra
```

> **Model note (2026-08-02):** the anchor per-message cost above is stable, but the pricing model on top of it has been restructured into three separate SKUs (server access, product pack, message pack). See section 11 for the current price sheet.

---

## 11. Pricing Model — Three-SKU (server access + product packs + message packs)

**Strategy:** merchants pay for exactly what they use, in three separately-priced buckets. This replaces the old bundled-tier model (Starter/Growth/Business at fixed monthly prices covering everything).

- **SKU 1 — Server Access** (recurring monthly): keeps the merchant's account and catalog alive. Mandatory. Three tiers by catalog ceiling.
- **SKU 2 — Product Pack** (one-time top-up): buy N product upload slots. Insert-only counter — deleting a product does not refund a slot.
- **SKU 3 — Message Pack** (one-time top-up, stackable, no self-expiry): buy N messenger messages. Multiple packs stack. Never expire on their own.

**Bangladesh market anchor:** part-time Facebook moderator = 8,000–15,000 BDT/month, senior social-media manager = 20,000–40,000. Every merchant profile below costs less than hiring a person.

**No time-expiry on message packs.** Merchant only re-buys when balance actually runs out.

**All profit numbers in this section are shown BOTH as gross AND net.** Gross = revenue minus direct COGS (messaging, enrichment, per-merchant infra). Net = gross minus fixed overhead (salaries, office, tools), variable overhead (payment fees, marketing, refund reserve) and 27.5% BD corporate tax. See sections 11.6 and 11.7 for the deductions and per-scale numbers.

> **⚠️ Pricing is provisional.** All prices below are the current working spec but will be re-tuned after real-world testing (different server configs, actual per-message OpenAI cost, live merchant usage patterns, competing offers). Treat this as v1.0 — expect a v2 adjustment before public launch.

> **📋 Fresh-install checklist:** all three SKU catalogs are **not auto-seeded**. After every clean `docker compose down -v` + `up`, log into the admin panel and manually create rows for the three server-access tiers (section 11.1), the four product packs (section 11.2), and the five message packs (section 11.3), using the exact values in the tables below. This doc is the authoritative spec.

### 11.1 SKU 1 — Server Access (recurring monthly, mandatory)

Target margin ~60%. Determines the maximum number of products the account can ever hold.

| Tier | Catalog max | Monthly price | Our cost | Profit | Margin |
|------|-------------|---------------|----------|--------|--------|
| **Basic** | 200 products | **650 BDT** | 250 | 400 | 62% |
| **Growth** | 700 products | **1,000 BDT** | 400 | 600 | 60% |
| **Pro** | 2,000 products | **1,750 BDT** | 700 | 1,050 | 60% |

Merchant pitch: *"Basic access is 650 BDT/month — less than a day's shop revenue — for your AI bot to run 24/7 with backups, updates, and support."*

### 11.2 SKU 2 — Product Pack (one-time top-up)

Bulk discount rewards larger uploads. Prices kept intentionally low — merchants must not feel gouged on the "one-time enrichment cost".

| Pack | Price | Per product |
|------|-------|-------------|
| 50 slots | **150 BDT** | 3.00 BDT |
| 100 slots | **250 BDT** | 2.50 BDT |
| 500 slots | **1,000 BDT** | 2.00 BDT |
| 1,000 slots | **1,500 BDT** | 1.50 BDT |

Merchant pitch: *"1,000 products AI-enriched forever for 1,500 BDT. Product photography alone would cost 20,000+ BDT."*

Rules:
- Cannot exceed the server tier's catalog ceiling
- Slots do not decrement on delete (token spend is sunk)
- Slots die with the catalog (see lifecycle in section 12)

### 11.3 SKU 3 — Message Pack (one-time, stackable, no self-expiry)

Higher margins here — merchants happily pay per-use because value is delivered per message. Every pack clears 54%+ margin. Multiple packs stack (buy 20K, use 5K, buy 20K more → balance = 35K).

| Pack | Price | Per msg | Our cost | Profit | Margin |
|------|-------|---------|----------|--------|--------|
| 5K messages | **850 BDT** | 0.170 | 255 | 595 | 70% |
| 20K messages | **2,900 BDT** | 0.145 | 1,020 | 1,880 | 65% |
| 50K messages | **7,000 BDT** | 0.140 | 2,550 | 4,450 | 64% |
| 100K messages | **12,500 BDT** | 0.125 | 5,100 | 7,400 | 59% |
| 200K messages | **22,000 BDT** | 0.110 | 10,200 | 11,800 | 54% |

Merchant pitch: *"20K messages = about 4,000 customer conversations for 2,900 BDT — 0.73 BDT per conversation. Cheaper than a single SMS."*

**Hard cutoff at balance = 0.** Bot stops responding — no soft-throttle, no hidden degradation. This is what makes the "you pay for what you get" model honest.

### 11.4 What a merchant actually pays vs. hiring a person

Bangladesh anchor: part-time FB moderator = 8,000–15,000 BDT/month.

| Merchant profile | Server tier | Products | Msgs/month | Setup month 1 | Monthly ongoing | Vs. hiring |
|------------------|-------------|----------|------------|---------------|-----------------|-----------|
| **Light** | Basic | 100 | 5K | 650 + 250 + 850 = **1,750 BDT** | **1,500 BDT** | 81% cheaper |
| **Mid** | Growth | 250 | 20K | 1,000 + 750 + 2,900 = **4,650 BDT** | **3,900 BDT** | 74% cheaper |
| **Heavy** | Pro | 1,000 | 100K | 1,750 + 1,500 + 12,500 = **15,750 BDT** | **14,250 BDT** | 53% cheaper vs. 2 hires |

### 11.5 Our GROSS profit per merchant per month (steady state, after month 1)

Direct COGS only — messaging cost, amortized enrichment, per-merchant infra share. Product pack profit amortized (roughly +20 / +50 / +125 BDT/month for light/mid/heavy).

| Merchant profile | Their monthly spend | Direct COGS | **Gross profit** |
|------------------|---------------------|-------------|------------------|
| **Light** | 1,500 BDT | ~505 | **~995 BDT** |
| **Mid** | 3,900 BDT | ~1,420 | **~2,480 BDT** |
| **Heavy** | 14,250 BDT | ~5,800 | **~8,450 BDT** |

**This is gross — not what we actually take home.** Net calculations in the next two sections deduct fixed overhead (salaries, office, tools), variable overhead (payment fees, marketing, refund reserve), and taxes.

### 11.6 Overhead + tax assumptions (deducted from gross to get net)

**Variable per-customer per-month:**
- Payment processing (bKash/Nagad merchant fee): 1.5% of revenue
- Marketing CAC amortized over 12-month customer lifetime: ~35 BDT/customer
- Refund / bad-debt reserve: 2% of revenue
- **Combined variable overhead: ~157 BDT per customer per month** (at the 3,495 avg revenue)

**Fixed monthly overhead (scales with team size, NOT with customer count):**

| Scale range | Team composition | Monthly fixed overhead |
|-------------|------------------|-----------------------|
| 1–20 customers | Solo founder (bare-minimum salary) | 40,000 BDT |
| 20–100 customers | Founder + 1 support | 85,000 BDT |
| 100–1,000 customers | 4-person team + office | 2.5 lakh BDT |
| 1,000–10,000 customers | 10-person team | 10 lakh BDT |
| 10,000–100,000 customers | 80–100-person team | 1 crore BDT |

**Corporate tax (Bangladesh):** 27.5% on pre-tax net profit. Losses are not taxed but do not refund.

### 11.7 NET profit projection at scale (60% light / 30% mid / 10% heavy mix)

Weighted-average revenue per customer per month: **3,495 BDT**
Weighted-average gross profit per customer per month: **2,186 BDT**

| Customers | Revenue/mo | Direct COGS | Variable OH | Fixed OH | Pre-tax net | Tax (27.5%) | **NET profit/mo** |
|-----------|-----------|-------------|-------------|----------|-------------|-------------|-------------------|
| **1** | 3,495 | 1,309 | 157 | 40,000 | -37,971 | 0 | **~38K BDT LOSS** |
| **20** | 69,900 | 26,180 | 3,140 | 40,000 | 580 | 160 | **~420 BDT** |
| **100** | 3.5 lakh | 1.31 lakh | 15,700 | 85,000 | 1.18 lakh | 32,423 | **~85,500 BDT** |
| **1,000** | 34.95 lakh | 13.09 lakh | 1.57 lakh | 2.5 lakh | 17.79 lakh | 4.89 lakh | **~12.9 lakh** |
| **10,000** | 3.5 crore | 1.31 crore | 15.7 lakh | 10 lakh | 1.63 crore | 44.8 lakh | **~1.18 crore** |
| **100,000** | 34.95 crore | 13.09 crore | 1.57 crore | 1 crore | 19.29 crore | 5.30 crore | **~14 crore BDT** |

**Key thresholds:**
- **~20 customers = break-even.** Below this, the founder is subsidizing customers from savings.
- **~100 customers = comfortable founder income** (~85K BDT/mo net).
- **~1,000 customers = fund a real team** (~13 lakh BDT/mo net supports 4-person office).
- **~100K customers = ~14 crore BDT/month net** (~168 crore/year). This is the "success" case.

Net profit is roughly **46% of gross profit** at all scales, once overhead + taxes are honestly counted.

### 11.7.1 GROSS vs NET side-by-side (for the marketing deck)

| Customers | Gross profit/mo | NET profit/mo | Gross → Net conversion |
|-----------|-----------------|---------------|-----------------------|
| 20 | 43,720 BDT | 420 BDT | 1% (barely break-even) |
| 100 | 2.19 lakh | 85,500 BDT | 39% |
| 1,000 | 21.9 lakh | 12.9 lakh | 59% |
| 100,000 | 30.2 crore | 14 crore | 46% |

At small scale, fixed overhead eats most of gross. At large scale, fixed overhead amortizes and net converges to ~50% of gross (with tax taking most of the remaining gap).

### 11.7.2 Sensitivity — what if the mix is worse?

**Pessimistic (80% light / 15% mid / 5% heavy):**
- Weighted avg revenue: 2,610 BDT/customer
- Weighted avg gross profit: 1,562 BDT/customer
- Net profit at 100K customers: ~9.8 crore BDT/month (~118 crore/year)

**Optimistic (40% light / 40% mid / 20% heavy):**
- Weighted avg revenue: 5,010 BDT/customer
- Weighted avg gross profit: 3,278 BDT/customer
- Net profit at 100K customers: ~22 crore BDT/month (~264 crore/year)

The realistic 60/30/10 gives ~14 crore/month — comfortably between the two extremes.

### 11.8 Manual entry data sheet — paste these into the admin panel after every fresh install

Every row below is exactly what to enter in the admin UI. `price_cents` = BDT × 100.

#### Server Access Tiers (3 rows)

| code | display_name | catalog_max | price_cents | duration_days | is_active |
|------|--------------|-------------|-------------|---------------|-----------|
| `basic` | Basic | 200 | 65000 | 30 | true |
| `growth` | Growth | 700 | 100000 | 30 | true |
| `pro` | Pro | 2000 | 175000 | 30 | true |

#### Product Packs (4 rows)

| code | display_name | product_slots | price_cents | is_active |
|------|--------------|---------------|-------------|-----------|
| `products_50` | 50 Product Slots | 50 | 15000 | true |
| `products_100` | 100 Product Slots | 100 | 25000 | true |
| `products_500` | 500 Product Slots | 500 | 100000 | true |
| `products_1000` | 1,000 Product Slots | 1000 | 150000 | true |

#### Message Packs (5 rows)

| code | display_name | messages | price_cents | is_active |
|------|--------------|----------|-------------|-----------|
| `messages_5k` | 5,000 Messages | 5000 | 85000 | true |
| `messages_20k` | 20,000 Messages | 20000 | 290000 | true |
| `messages_50k` | 50,000 Messages | 50000 | 700000 | true |
| `messages_100k` | 100,000 Messages | 100000 | 1250000 | true |
| `messages_200k` | 200,000 Messages | 200000 | 2200000 | true |

**Total rows to enter after a fresh install: 12** (3 server tiers + 4 product packs + 5 message packs).

---

## 12. Page Account, Purchase Flow & Enforcement Rules

**Core principle:** every Facebook page has exactly one `page_accounts` row. It tracks the active server-access tier, the paid-through date, the purchased-vs-used product-slot counter (insert-only), and the running message balance (sum of all stacked message packs). Every SKU purchase writes a `purchases` audit row and updates the page account. No page account row = no bot.

### 12.1 The `page_accounts` table

One row per page. Created at page-connect. All counters live here.

```sql
CREATE TABLE page_accounts (
    id                          BIGSERIAL PRIMARY KEY,
    page_id                     UUID NOT NULL UNIQUE REFERENCES pages(id) ON DELETE CASCADE,

    -- Server access (SKU 1) — recurring monthly
    server_tier_id              UUID REFERENCES server_access_tiers(id),
    server_paid_until           TIMESTAMPTZ,        -- next payment deadline
    server_status               TEXT NOT NULL,      -- active | grace | lapsed

    -- Products (SKU 2) — insert-only counter
    product_slots_purchased     INT NOT NULL DEFAULT 0,   -- lifetime slots bought
    product_slots_used          INT NOT NULL DEFAULT 0,   -- lifetime inserts (never decrements)

    -- Messages (SKU 3) — stacked balance
    messages_remaining          INT NOT NULL DEFAULT 0,   -- sum of all packs minus used
    messages_depleted_at        TIMESTAMPTZ,              -- when balance first hit 0 (nullable)

    -- Catalog lifecycle
    catalog_status              TEXT NOT NULL,     -- active | messages_depleted | access_lapsed | deleted

    created_at                  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at                  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX ON page_accounts (server_paid_until) WHERE server_status = 'active';
CREATE INDEX ON page_accounts (messages_depleted_at) WHERE catalog_status = 'messages_depleted';
```

### 12.2 The `purchases` table

Audit log of every SKU purchase — server access renewals, product packs, message packs. Immutable append-only.

```sql
CREATE TABLE purchases (
    id                     BIGSERIAL PRIMARY KEY,
    page_id                UUID NOT NULL REFERENCES pages(id) ON DELETE CASCADE,
    sku_type               TEXT NOT NULL,         -- server_access | product_pack | message_pack
    sku_ref_id             UUID NOT NULL,         -- FK into the matching catalog table
    amount_paid_cents      INT NOT NULL,
    payment_method         TEXT NOT NULL,         -- cash | bkash | nagad | bank_transfer | other
    payment_ref            TEXT,
    payment_note           TEXT,
    -- Snapshot of what was granted (for audit even if catalog row changes later)
    granted_product_slots  INT DEFAULT 0,
    granted_messages       INT DEFAULT 0,
    granted_server_days    INT DEFAULT 0,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX ON purchases (page_id, created_at DESC);
```

### 12.3 Enforcement rules (all hard gates in code)

#### R1 — Server access must be current for anything to happen
Every inbound webhook message, every product upload, every SKU purchase attempt first checks:
```
IF page_accounts.server_status != 'active'
   REJECT with: "Your server access has lapsed. Please renew to continue."
```

#### R2 — Product upload slot check (fires at every product insert)
```
IF product_slots_used + rows_in_this_upload > product_slots_purchased
   REJECT upload with: "You have N slots remaining. This upload needs M.
                        Buy a product pack, or upload fewer rows."
```
Insert-only counter — deleting products does NOT return slots (LLM enrichment + embedding tokens were spent at upload time; we do not refund sunk cost).

Also enforce: `product_slots_purchased ≤ server_tier.catalog_max` (Basic tier can't accumulate 3,000 slots).

#### R3 — Message balance hard cutoff (fires per incoming webhook message)
```
IF messages_remaining <= 0
   AUTO-REPLY: "This shop's messaging balance has run out.
                Please contact the owner to top up."
   DO NOT run intent classify / search / rerank / any billable step.
   Set page_accounts.messages_depleted_at = NOW() if NULL.
```
No soft degradation, no partial service. Bot is either on or off. This is what makes "pay for what you use" honest.

Successful message processing decrements: `messages_remaining -= 1`.

#### R4 — Message-pack purchase — no product prerequisite (relaxed 2026-08-02)
Previously required at least one product uploaded before a merchant could buy messages. Dropped so merchants can pre-buy the whole bundle (server + product pack + message pack) in one sitting during onboarding — the natural e-commerce checkout flow.

The message balance simply sits on the account until the merchant uploads products. The messenger webhook's product-count gate keeps the bot silent (and therefore not decrementing the balance) until the catalog has at least one row.

```
IF request.sku_type = 'message_pack' AND server_status != 'active'
   REJECT with: "Renew server access before buying a message pack (rule R5)."
```
The only remaining prerequisite for a message-pack purchase is R5 (active server access).

#### R5 — Product-pack purchase requires current server access
```
IF request.sku_type = 'product_pack' AND server_status != 'active'
   REJECT with: "Renew server access before buying a product pack."
```

#### R6 — Multiple message packs stack (no ceremony)
On successful message-pack purchase: `messages_remaining += pack.messages`. That is the entire logic. No "expiry" per pack, no LIFO/FIFO — one running balance.

#### R7 — Catalog lifecycle state machine (fires by daily cron)
| Trigger | Transition | Action |
|---------|-----------|--------|
| `messages_remaining` hits 0 | `catalog_status: active → messages_depleted` | Set `messages_depleted_at = NOW()`. Bot stops (R3). Catalog kept intact. |
| Message pack purchased while `messages_depleted` | `→ active` | `messages_depleted_at = NULL`. Bot resumes. |
| 90 days since `messages_depleted_at` without top-up | `→ deleted` | Hard-delete all products + embeddings + failed_products rows. `product_slots_used = 0`. Merchant must re-buy everything to restart. |
| Server access lapses (30 days past `server_paid_until`) | `catalog_status → access_lapsed` | Hard-delete same as above. All packs voided (`messages_remaining = 0`, `product_slots_purchased = 0`). |

#### R8 — Server access grace period
| Days past `server_paid_until` | Server status | Bot behavior |
|-------------------------------|---------------|--------------|
| 0 | `active` | Normal |
| 1 – 7 | `grace` | Normal service, yellow banner in page-owner panel |
| 8 – 14 | `grace` | Chat replies append: "This shop's service is expiring, please renew." |
| 15 – 30 | `grace` | Bot read-only, admin can renew with no data loss |
| ≥ 30 | `lapsed` | R7 catalog wipe. Restart requires fresh purchase of everything. |

#### R9 — Every cost row must carry `page_id`
- Enforced at insert time (NOT NULL FK in `cost_logs`)
- Enables per-page P&L
- Enables profit analysis per merchant profile (are light merchants actually profitable?)

#### R10 — All SKU catalog changes go through admin-only endpoints
Only admin can create/edit/deactivate rows in `server_access_tiers`, `product_packs`, `message_packs`. Merchants can only *purchase* — the price sheet is locked from their side.

### 12.4 Real-world scenarios

**Scenario A — New merchant onboarding.**
Admin creates a `pages` row and a `page_accounts` row → merchant pays for Basic server access (recorded in `purchases` + `page_accounts.server_paid_until = NOW() + 30 days`) → merchant pays for 100-product pack (`product_slots_purchased = 100`) → merchant uploads 100 products (`product_slots_used = 100`) → merchant pays for 5K message pack (`messages_remaining = 5000`) → `catalog_status = active` → bot goes live.

**Scenario B — Merchant uploads 100 products, later deletes 30.**
`product_slots_used = 100` (not 70 — deletes don't refund). Merchant now has 0 free slots. To upload again they must buy another product pack.

**Scenario C — Message balance depletes at day 12.**
R3 fires — bot auto-replies with "balance run out, contact owner". `messages_depleted_at = 2026-01-12`. 90-day timer starts. Merchant sees banner "Catalog will be deleted on 2026-04-12 if no message pack purchased."

**Scenario D — Merchant buys 20K message pack at day 30 while depleted.**
`messages_remaining = 0 + 20000 = 20000`. `messages_depleted_at = NULL`. `catalog_status = active`. Bot resumes immediately. Catalog untouched. Timer canceled.

**Scenario E — Merchant depletes messages, ignores for 90 days.**
Day 90 cron: `catalog_status → deleted`. All 100 products + embeddings dropped. `product_slots_used = 0`, `product_slots_purchased = 0`. To restart: buy server access renewal (if lapsed too), buy product pack, buy message pack, re-upload catalog. Nothing salvageable.

**Scenario F — Merchant with 5K remaining stacks another 20K pack.**
`messages_remaining = 5000 + 20000 = 25000`. Both packs simply add to the balance. No separate expiry tracking per pack.

**Scenario G — Server access unpaid for 20 days but messages still flowing.**
Day 1–7: `grace`, normal service. Day 8–14: chat responses append renewal reminder. Day 15–30: bot goes read-only despite message balance still positive. Day 30+: catalog wiped, balance voided.

**Scenario H — Merchant on Basic (200 max) wants to upgrade to Growth (700 max).**
Just pay Growth's monthly price at next server renewal (or prorated diff mid-cycle). `server_tier_id` updates. Product slots already purchased carry over. Products stay. Nothing else changes.

**Scenario I — Merchant with 3 Facebook pages.**
3 separate `page_accounts` rows. Each has its own server access, its own product/message balances, its own catalog, its own P&L in `cost_logs`. Admin panel shows 3 independent dashboards.

### 12.5 Where each rule is enforced in code

| Rule | Fires at | Layer |
|------|----------|-------|
| R1 | Every webhook / upload / purchase entry point | AccountGuard middleware |
| R2 | Product insert (bulk upload commit) | UploadService |
| R3 | Every `POST /webhook` inbound message | MessageDispatcher |
| R4 | `POST /purchases` (sku_type = message_pack) | PurchaseService |
| R5 | `POST /purchases` (sku_type = product_pack) | PurchaseService |
| R6 | `POST /purchases` (sku_type = message_pack) success | PurchaseService |
| R7 | Daily cron `catalog_lifecycle` | LifecycleWorker |
| R8 | Daily cron `server_grace_check` | LifecycleWorker |
| R9 | ORM insert guard on cost_logs | CostLogger service |
| R10 | Admin-only route decorators | Admin router |

---

## 13. Build Order (embeddings are v1, not v1.1)

### Phase 0 — Local Development Foundation (Days 1–2, before any feature code)
- [x] `docker-compose.yml` with `api`, `postgres` (using `pgvector/pgvector:pg16`) — Redis deferred to Phase 2
- [x] `Dockerfile` for the FastAPI app
- [x] `.env` gitignored, `.env` used directly (no `.env.example` yet)
- [x] App reads `DATABASE_URL`, `OPENAI_API_KEY`, admin credentials from env — no hardcoded hosts
- [x] `Base.metadata.create_all()` wired so a fresh `docker compose up` produces a working schema
- [ ] `pytest` runnable inside the api container against the same containerized postgres
- [x] `ngrok` documented in `backend/README.md` for exposing local `:80/webhook` to Meta

### Phase 1 — Full Pipeline End-to-End (Weeks 1–3, all runs locally in Docker)

**Pricing infrastructure (three-SKU model — supersedes the old bundled `plans` table)**
- [x] ~~`plans` catalog table + admin CRUD~~ — **superseded**: initial single-`plans` build (merged 2026-08-02) has been dropped and replaced by the three-SKU model.
- [x] **`server_access_tiers` table + admin CRUD + admin UI** (list/create/edit/delete via `/admin/server-access-tiers` — merged 2026-08-02)
- [x] **`product_packs` table + admin CRUD + admin UI** (`/admin/product-packs`)
- [x] **`message_packs` table + admin CRUD + admin UI** (`/admin/message-packs`)
- [x] **Frontend admin pages for the three SKU catalogs** with a shared `CatalogPage` component + thin per-SKU wrappers; sidebar links added
- [x] **Old `plans` + `llm_subscriptions` tables dropped, all subscription code deleted from backend** (routes, service, repo, schemas); legacy frontend subscription import points now throw a "moved to page-accounts" stub
- [x] **`page_accounts` table** — one row per page tracking server_tier, server_paid_until, server_status, product_slots_purchased/used, messages_remaining, messages_depleted_at, catalog_status. Auto-created on first access.
- [x] **`purchases` audit table** — immutable append-only log of every SKU purchase with snapshot of what was granted (slots / messages / server days).
- [x] **`cost_logs` table** — replaces the old `llm_usage_logs`. Per-operation cost row (LLM/embedding/webhook message) with page_id, operation, model, tokens_in/out, cost_usd, cost_bdt, endpoint, extra JSONB. Server infra cost NOT logged yet — rolls up as a monthly line once on AWS.
- [x] **`app/cost_logger.py`** helper with `log_cost()` API used by every hot path; auto-derives BDT↔USD from `USD_TO_BDT_RATE` env var; anchor per-message cost = 0.051 BDT (master plan section 10).
- [x] **Admin: per-page purchase endpoint** `POST /admin/pages/{id}/purchases` records any of the three SKU types and updates page_account counters atomically.
- [x] **Admin endpoints for account, purchases, costs** — `GET /admin/pages/{id}/account`, `.../purchases`, `.../costs`, `.../costs/summary`.
- [x] **Admin frontend Page Accounts page** — sidebar link, page dropdown, live account state cards, cost summary, purchases table, cost-log table, Record Purchase modal driven by the three catalog SKUs.
- [x] Enforcement rule **R1** (server access must be current) — `_llm_gate_check` in messenger blocks webhook if `server_status != "active"`.
- [x] Enforcement rule **R2** (product slot check) — upload endpoint rejects if insufficient slots; counter incremented at upload commit; deletes never refund.
- [x] Enforcement rule **R3** (message balance hard cutoff) — webhook decrements `messages_remaining` per inbound message; gate blocks when balance = 0; sets `messages_depleted_at`.
- [x] Enforcement rules **R4 & R5** (purchase prerequisites) — R4 relaxed 2026-08-02: message_pack now only requires active server access (was: also required at least one product uploaded). R5 unchanged: product_pack refuses unless server active. This lets merchants pre-buy the full bundle in one checkout.
- [x] Enforcement rule **R6** (message packs stack) — purchase_service simply adds pack.messages to running balance; multiple stack.
- [ ] Enforcement rule **R7** (catalog lifecycle daily cron: messages_depleted → 90-day → hard-delete) — state machine transitions coded; daily cron not yet wired.
- [ ] Enforcement rule **R8** (server grace-period daily cron: 30-day → hard-delete + void packs) — refresh_status computes grace/lapsed on read; daily cron not yet wired.
- [x] Enforcement rule **R9** (cost_logs FK to pages, page_id required in practice; nullable at DB layer to allow pre-account bootstrap costs).
- [x] **Page-owner dashboard endpoints** — `GET /page/me/account` returns server tier, product slots used/remaining, messages_remaining, catalog status, recent purchases, cost summary; `GET /page/me/costs` returns per-page cost log.
- [x] **Page-owner "My Account" frontend** — `/page/login` (username + password against `POST /page/login`) + `/page/dashboard` protected by a separate `page_token` guard. Shows status pills, big-number metrics for slots + messages, danger/warning banners at low balances, tier + catalog + all-time cost cards, recent purchases and cost-log tables. Own stripped layout with no admin sidebar — merchant only ever sees their own page. Merged 2026-08-02.

**Upload pipeline**
- [ ] All six upload gates (G1–G6), with R2 wired into the row-validation step
- [ ] **Tiktoken pre-flight guards in Phase U4 and Phase U5 (dynamic batch packing, safe truncation, oversized-input escalation)**
- [ ] **`failed_products` table + admin panel review UI + inline edit-and-retry flow**
- [ ] LLM enrichment (dynamic batch, default 2) with Tenacity retries
- [ ] **Embedding generation + pgvector HNSW index — from day one**
- [ ] `cost_logs` table with `page_id` on every row (R9)

**Search + recommender**
- [ ] Postgres FTS with weighted `tsvector`
- [ ] pgvector cosine search
- [ ] RRF fusion of FTS + vector
- [ ] LLM listwise reranker
- [ ] Business ranking rule (S4.5: top-5 by relevance, then price DESC)
- [ ] Confidence gate + varied response formatting

**Messaging + logging**
- [ ] Meta webhook wiring — every message enforces R3 (hard cutoff at balance = 0)
- [ ] **`customers` table + auto-upsert on every inbound message; Graph API name/locale fetch on first-seen**
- [ ] **File-based logging infrastructure**: `logs/costs/YYYY-MM-DD.jsonl` (daily rotate) + `logs/pages/{page_id}/customers/{psid}.jsonl` (per-customer, size-rotated) + `logs/pages/{page_id}/system.jsonl`; gitignored, `chmod 640`
- [ ] **Merchant admin "Customers" tab** with required page dropdown, filter/search, click-through to full JSONL conversation history

**Ship**
- [ ] **Ship to production (AWS EC2 single-box layout, section 2C).**

### Phase 2 — Plan Lifecycle + Recommender + Cache (Week 4)
- **Plan transition endpoints: upgrade / downgrade / flavor-swap (R5, R7, R8)**
- **Renewal cron with grace / expiry / archival (R6, R9)**
- "Similar to X" + "session basket" recommender (same pgvector layer, ~1 day of work)
- Build eval set: 200 real customer queries → expected product IDs (mined from Phase 1 logs)
- Redis hot query cache (co-located on EC2 at MVP scale)
- Admin cost dashboard with per-page P&L breakdown

### Phase 3 — Polish + Growth (Weeks 5+)
- Bangla/Banglish query audit from real logs
- Merchant analytics ("top searched", "zero-result queries")
- Rich product cards in Messenger with the merchant's Facebook `post_url` embedded as a preview (Messenger auto-unfurls the post's image and text — we host nothing)
- Order-intent handoff
- Flex-swap tier toggle UI in admin panel

---

## 14. What We Deliberately Do NOT Do

- ❌ Local LLM / Ollama
- ❌ Pinecone / Weaviate / dedicated vector DB — pgvector on RDS is enough < 10,000 merchants
- ❌ Elasticsearch — Postgres FTS + pgvector is enough
- ❌ Cohere / Voyage rerank API — LLM listwise rerank is 10× cheaper
- ❌ Image embeddings / photo search
- ❌ Fine-tuning our own model
- ❌ A "no-embeddings" tier — decided against; embeddings from day one
- ❌ Behavioral-history personalization — no data day 1; revisit at 10K merchants
- ❌ Elasticsearch `p_associations`, Redis-graph SIMILAR edges — over-engineered for our scale

---

## 15. Success Metrics

- **Search accuracy:** ≥ 90% top-1 correct on eval set
- **Per-message cost:** stays ≤ 0.06 BDT after cache
- **Per-merchant monthly profit:** ≥ tier target (Starter 3K, Growth 6K, Business 10K)
- **P95 end-to-end latency:** < 2.5 s
- **Merchant retention:** > 80% monthly

---

## TL;DR

1. **One canonical CSV schema** (section 3.2). Unknown columns ignored, required = `product_name` + `price`, everything else optional.
2. **Six validation gates** (G1–G6) from file open → row check → cost consent → enrichment → embedding → atomic DB commit. Bad rows never poison the batch; bad batches never poison the upload.
3. **Embeddings from day one** (no "no-embeddings" version). `text-embedding-3-small` (1536 dims) in pgvector HNSW.
4. **Every message: intent → FTS + pgvector → RRF → LLM rerank → varied reply + 3 "you may also like".** Per-message cost ~0.05 BDT after Redis cache.
5. **Pricing = three separate SKUs** (section 11): monthly **Server Access** (Basic 650 / Growth 1,000 / Pro 1,750 BDT — mandatory recurring), **Product Packs** (150/250/1000/1500 BDT for 50/100/500/1000 slots — one-time), and **Message Packs** (850–22,000 BDT for 5K–200K messages — one-time, stackable, never self-expire). Bangladesh anchor: every merchant profile costs less than hiring a moderator.
6. **Message balance is a HARD cutoff at 0** — no soft ceiling, no hidden throttling. Bot either has credits or it doesn't. This is what makes "pay for what you use" honest.
7. **100K-merchant target math (NET after overhead + taxes, not just gross):** ~14 crore BDT/month net profit at realistic 60/30/10 mix (~168 crore BDT/year). Break-even at ~20 customers, comfortable founder income at ~100, real team at ~1,000. Full breakdown with fixed-overhead assumptions, variable overhead, and 27.5% BD corporate tax deduction in section 11.7. Gross vs net side-by-side in 11.7.1, mix sensitivity in 11.7.2.
8. **Every page has one `page_accounts` row** — tracks server tier + paid_until + product slots used/purchased + running message balance. Every SKU purchase writes a `purchases` audit row. Ten enforcement rules (R1–R10, section 12.3) cover: server access required (R1), product slot check on upload (R2), message balance hard cutoff (R3), message pack only needs active server, no product prerequisite (R4, relaxed 2026-08-02), no product pack without server access (R5), message packs stack (R6), 90-day catalog auto-delete when messages depleted (R7), 30-day server grace then wipe (R8), every cost row tagged with page_id (R9), SKU catalogs are admin-only (R10).
9. **Business ranking rule (S4.5):** after the reranker gives us 10 candidates, we return the top 5 by relevance sorted by **price descending** — maximises merchant margin per sale without ever showing an irrelevant product. Adds < 1 ms, 0 BDT.
10. **Infra starts as one EC2 box** (FastAPI + Postgres + Redis co-located), graduates to RDS at ~100 merchants, ElastiCache at ~1,000. **No S3** — uploaded files go straight to Postgres and are discarded. Merchants who cancel just re-upload; expired accounts (90+ days unpaid) are hard-deleted, not archived.
11. **Two-stage architecture:** local dev runs entirely in Docker Compose (`pgvector/pgvector:pg16` + `redis:7-alpine` + our FastAPI image) — no AWS account needed to build or test end-to-end. Production is the same Dockerfile with different env vars pointing at AWS-managed services. See section 2A vs 2C.
12. **Tiktoken pre-flight gates in Phase U4 and U5** protect every LLM call from token-limit breakage: dynamic batch packing (default 2, shrinks to 1 automatically, safe truncation on embedding inputs at 7,000 tokens). Anything that still cannot pass lands in the **`failed_products` table** (section 3.6) — merchants see it in the admin panel with plain-language reasons and can Edit-and-retry or Discard. Nothing is ever silently lost.
13. **Every inbound customer message upserts a row in the `customers` table** (section 3.7) — one row per unique PSID per page, with name/locale fetched from Meta Graph API on first-seen. Admin panel exposes a "Customers" tab with a **required page dropdown** — merchants see customers per page, never cross-page.
14. **Two parallel logging surfaces** (section 3.8): DB tables answer aggregation questions ("how much this month?"); JSON Lines files answer replay questions ("what did this customer say word-for-word?"). File layout: `logs/costs/YYYY-MM-DD.jsonl` (daily) and `logs/pages/{page_id}/customers/{psid}.jsonl` (one file per customer, rotated at 10 MB). 10 customers on a page = 10 log files, exactly as asked. Gitignored, `chmod 640`, hard-deleted with the page on Rule R6 day 90.
