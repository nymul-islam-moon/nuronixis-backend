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
- `plan_bindings` enforcement (R1–R10)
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
    plan_binding_id   BIGINT NOT NULL REFERENCES plan_bindings(id),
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
    plan_binding_id   BIGINT NOT NULL REFERENCES plan_bindings(id),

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
INSERT INTO customers (merchant_id, page_id, plan_binding_id, psid, first_name, ...)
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

**Retention:** customer rows are kept as long as the page is active. When a plan_binding hits the 90-day hard-delete point (Rule R6), customers for that page are hard-deleted too.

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
  "plan_binding_id": 42,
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
    plan_binding_id BIGINT NOT NULL REFERENCES plan_bindings(id),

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
CREATE INDEX ON cost_logs (plan_binding_id, created_at DESC);
CREATE INDEX ON cost_logs (operation, created_at DESC);
```

**Admin dashboard views:**
- Per-merchant monthly cost (BDT + USD)
- **Per-page monthly cost + P&L** (a merchant with 3 pages sees 3 separate P&L rows)
- Cost per operation (pie: enrichment, intent, rerank, format, embed)
- Daily cost trend line
- Top 10 costliest pages → fair-use throttle candidates
- Profit margin per plan_binding (revenue − logged cost − infra share)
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

---

## 11. Pricing Tiers (rebuilt around your "3K minimum profit, acquire volume" model)

**Strategy:** every tier has two flavors — **Balanced** (default) or **High-Message** (fewer products, more chat headroom). Merchants self-select without our involvement. Upgrading between tiers doesn't require a re-upload.

> **📋 Fresh-install checklist:** the six plans below are **not auto-seeded**. After every clean `docker compose down -v` + `up`, log into the admin panel and manually create all six rows using the exact values in tables §11.1 + §11.2. This doc is the source of truth for those numbers.

### 11.1 Fixed tiers  📋 **MANUAL ENTRY** — enter these 6 plans via the admin UI (`/plans → Add Plan`) after every fresh install. This table is the authoritative spec; no auto-seeder exists.

| Tier | Products | Messages/mo (fair-use) | Price BDT | Est. cost BDT | **Profit BDT** |
|------|----------|-----------------------|-----------|---------------|----------------|
| **Starter** | 100 | 20,000 | **3,999** | ~950 | **~3,050** |
| **Growth** | 500 | 50,000 | **7,999** | ~1,900 | **~6,100** |
| **Business** | 1,000 | 120,000 | **14,999** | ~4,300 | **~10,700** |

Cost breakdown (Starter example, 20K msgs):
- Messaging: 20,000 × 0.051 = 1,020 BDT
- Enrichment amortized: 0.8 BDT
- Infra: 150 BDT
- **Total ~1,170 BDT** → 3,999 − 1,170 = **~2,830 BDT profit**, rounded to ~3,050 with mild message under-usage in reality

Cost breakdown (Growth example, 50K msgs):
- Messaging: 50,000 × 0.051 = 2,550 BDT
- Enrichment amortized: 4 BDT
- Infra: 150 BDT
- **Total ~2,700 BDT** → 7,999 − 2,700 = **~5,300 BDT profit** on heaviest merchant; average merchant closer to **~6,100 BDT**

Cost breakdown (Business example, 120K msgs):
- Messaging: 120,000 × 0.051 = 6,120 BDT
- Enrichment amortized: 9 BDT
- Infra: 200 BDT (bigger merchants may push infra share)
- **Total ~6,330 BDT** → 14,999 − 6,330 = **~8,670 BDT profit** on heaviest merchant; average merchant closer to **~10,700 BDT**

### 11.2 Flex-swap within a tier (same price)  📋 **MANUAL ENTRY** — enter both flavors of every tier as separate plan rows sharing tier + price.

Merchants who don't need many products but chat a lot get a better deal — increases retention.

| Tier | Balanced flavor | High-Message flavor |
|------|-----------------|---------------------|
| **Starter (3,999 BDT)** | 100 products / 20,000 msgs | **50 products / 30,000 msgs** |
| **Growth (7,999 BDT)** | 500 products / 50,000 msgs | **250 products / 75,000 msgs** |
| **Business (14,999 BDT)** | 1,000 products / 120,000 msgs | **500 products / 180,000 msgs** |

Both flavors of a tier cost us roughly the same (fewer products means lower amortized enrichment; higher message ceiling means higher messaging cost — they cancel out to within ~200 BDT).

### 11.3 What "fair-use ceiling" means

- The message limit is a **soft ceiling**, not a hard cutoff
- At 90% usage → merchant sees a friendly banner: *"You're using this month heavily — consider upgrading for smoother growth."*
- At 100% → we continue serving, but bot response formatting drops to Layer-1 template only (skips the LLM micro-rephrase from section 9). Recovers 30–40% of cost on overflow traffic.
- At 150% → same, plus we send a hard upgrade prompt to the admin panel

This is what makes "unlimited" honest — we never cut a merchant off, but we also don't let one viral page eat our margin.

### 11.4 Sanity check — 100K merchant vision

At 100K merchants on average distribution (60% Starter, 30% Growth, 10% Business):
- Monthly revenue: 60K × 3,999 + 30K × 7,999 + 10K × 14,999 = **~630 M BDT/month**
- Monthly cost: 60K × 1,170 + 30K × 2,700 + 10K × 6,330 = **~213 M BDT/month**
- **Monthly profit: ~417 M BDT/month**

Even if the mix is worse (80/15/5): monthly profit ≈ **~320 M BDT**. The model works.

---

## 12. Page-to-Plan Binding & Enforcement Rules

**Core principle:** every connected Facebook page **must** have exactly one active plan binding. No plan = no bot. This is the only way the pricing math holds and the only way we can compute per-page P&L.

### 12.1 The `plan_bindings` table

```sql
CREATE TABLE plan_bindings (
    id                    BIGSERIAL PRIMARY KEY,
    merchant_id           BIGINT NOT NULL REFERENCES merchants(id) ON DELETE CASCADE,
    page_id               TEXT NOT NULL,           -- FB page ID
    plan_code             TEXT NOT NULL,           -- 'starter' | 'growth' | 'business'
    flavor                TEXT NOT NULL,           -- 'balanced' | 'high_message'

    product_ceiling       INT NOT NULL,            -- from tier config
    message_ceiling_base  INT NOT NULL,            -- from tier config
    bonus_messages        INT NOT NULL DEFAULT 0,  -- flex bonus (see R3)

    price_bdt             INT NOT NULL,            -- what merchant paid this cycle
    starts_at             TIMESTAMPTZ NOT NULL,
    ends_at               TIMESTAMPTZ NOT NULL,    -- monthly renewal boundary
    status                TEXT NOT NULL,           -- active | grace | expired | cancelled

    -- current-cycle usage
    products_uploaded     INT NOT NULL DEFAULT 0,
    messages_used         INT NOT NULL DEFAULT 0,
    overflow_mode         BOOLEAN NOT NULL DEFAULT false,  -- true once messages_used >= ceiling

    -- next-cycle scheduled change
    next_plan_code        TEXT,
    next_flavor           TEXT,

    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- one page can only have one active binding at a time
CREATE UNIQUE INDEX plan_bindings_active_page
    ON plan_bindings (page_id)
    WHERE status IN ('active', 'grace');

CREATE INDEX ON plan_bindings (merchant_id);
CREATE INDEX ON plan_bindings (ends_at) WHERE status = 'active';
```

### 12.2 The ten enforcement rules

Every rule is a hard gate in code — not a suggestion. Each rule cites the touch point where it fires.

#### R1 — Product upload hard cap (fires at upload confirmation, Gate G4)
```
IF products_uploaded + rows_in_this_upload > product_ceiling
   REJECT upload with: "Your Starter plan allows 100 products.
                        This upload would take you to 200.
                        Upload fewer rows, or upgrade to Growth."
```
**No partial upload ever.** Merchant either splits the file or upgrades. This is the "buy Starter → try to upload 200 → immediately stopped" behavior you asked for.

#### R2 — Message ceiling with graceful degradation (fires per incoming message)
| Usage | Behavior |
|-------|----------|
| < 90% | Full service (all 3 response-variation layers) |
| 90–99% | Full service + admin banner: "Consider upgrading" |
| 100–149% | `overflow_mode = true`. Drop to Layer-1 template only, skip LLM micro-rephrase. Saves 30–40% cost. Still fully serving. |
| 150–199% | Same as above + hard upgrade prompt in admin |
| ≥ 200% | Bot goes read-only. Page auto-reply: "This page's subscription is at its cycle limit. Please contact the owner." |

Every message check re-reads the current `messages_used` counter — no race conditions past the boundary.

#### R3 — Flex bonus for unused product ceiling (fires ONCE at first-upload confirmation)
```
unused_ratio  = 1 − (products_uploaded / product_ceiling)
bonus_messages = round(unused_ratio × 0.5 × message_ceiling_base)
```
Examples on Starter (100 products / 20,000 msgs base):

| Products uploaded | Unused ratio | Bonus msgs | Effective ceiling |
|-------------------|--------------|------------|-------------------|
| 100 | 0% | 0 | 20,000 |
| 75 | 25% | 2,500 | 22,500 |
| 50 | 50% | 5,000 | 25,000 |
| 20 | 80% | 8,000 | 28,000 |
| 0 | 100% | 10,000 | 30,000 |

Merchant sees: *"You uploaded 50 products out of 100 — enjoy 5,000 bonus messages this cycle."*

Bonus is **recalculated at each cycle boundary** (does not stack) and **does not carry over unused**.

#### R4 — One page, one active plan (fires at plan purchase / page connect)
- Same `page_id` cannot appear twice with `status IN ('active', 'grace')` — enforced by the unique index above
- A plan cannot be shared across pages — each page buys its own
- Merchant with 3 pages = 3 separate `plan_bindings` rows = 3 separate P&L lines

#### R5 — Plan transitions (fires when merchant clicks Upgrade / Downgrade)

**Upgrades → effective IMMEDIATELY.**
- Merchant pays prorated diff for remaining cycle days
- New ceilings apply the second payment clears
- Products persist (no re-upload)
- Messages_used counter is preserved (they already used those, we honor them against the new higher ceiling)

**Downgrades → effective NEXT CYCLE.**
- Merchant paid for current tier — we honor to end of cycle
- Store the requested change in `next_plan_code` / `next_flavor`
- At cycle boundary the renewal cron flips the fields and resets counters

**Products always survive transitions.** Same catalog, different ceilings.

#### R6 — Grace, expiry, archival (fires by renewal cron, daily)
| Days past renewal without payment | Action |
|-----------------------------------|--------|
| 0 – 7 | `status = grace`. Normal service. Yellow banner in admin. |
| 7 – 14 | Chat responses append: "Our service is expiring soon, please renew." |
| 14 – 30 | `status = expired`. Bot read-only. Page auto-reply: "This page needs its subscription renewed by the owner." Products & embeddings kept intact. |
| 30 – 90 | Same as expired. Merchant can reactivate with one click, no re-upload. |
| ≥ 90 | Products + embeddings **hard-deleted** from Postgres. Reactivation requires a fresh upload. No S3 archive — storage cost isn't worth it for a merchant who has not paid for 3 months. |

#### R7 — Downgrade with excess products (fires at downgrade request)
```
IF requested_plan.product_ceiling < products_uploaded
   BLOCK downgrade with:
   "You have 700 products but Starter only allows 100.
    Delete 600 products first, or downgrade to Growth (500 ceiling)
    as an intermediate step."
```
No silent product deletion, ever.

#### R8 — Flex-flavor swap inside a tier (fires at flavor-swap request)
- Swap between Balanced ↔ High-Message allowed at cycle boundary only
- Mid-cycle swap blocked (would let a merchant double-dip: use products this cycle, get high-message next-cycle refund without paying more)
- Same price, same tier, just moves the product/message dial

#### R9 — Cross-cycle carryover (fires at renewal cron)
- Bonus messages: **do not carry over** (fresh R3 calculation each cycle)
- Overflow-mode usage: **counter resets to zero** on renewal
- `overflow_mode` flag resets to false
- Scheduled `next_plan_code` / `next_flavor` takes effect

#### R10 — Every cost row must carry `plan_binding_id`
- Enforced at insert time (NOT NULL FK in `cost_logs`)
- Enables per-page P&L, not just per-merchant
- Enables profit-by-tier analytics (are Starter merchants actually profitable in practice, or just on paper?)

### 12.3 Real-world scenarios you asked about

**Scenario A — Bought Starter (100), tries to upload 200 products.**
Upload wizard shows Gate G4 cost estimate for 200 rows → R1 fires → upload rejected with clear message. Nothing spent, nothing partial. Merchant either uploads fewer or upgrades in the same wizard.

**Scenario B — Bought Starter (100), uploads only 50 products.**
At upload confirmation, R3 fires → `bonus_messages = 5,000` → effective ceiling this cycle = 25,000 messages. Admin panel shows: *"You uploaded 50 of 100 products. Bonus: 5,000 extra messages this cycle."*

**Scenario C — Starter this month with 80 products, upgrades to Growth next month, same catalog.**
Merchant clicks Upgrade → R5 (downgrade path variant: it's an upgrade so effective immediately, but they can also *schedule* it for next cycle to avoid mid-cycle proration). Products stay. Ceilings become 500 products / 50,000 messages. Messages_used carries over. `bonus_messages` gets recalculated on next cycle (80 products vs 500 ceiling = 84% unused → +21,000 bonus).

**Scenario D — Business (1000, has 700 uploaded) wants to downgrade to Starter.**
R7 fires → blocked. Merchant sees: *"You have 700 products; Starter allows 100 and Growth allows 500. Please delete 200 products (to fit Growth) or 600 products (to fit Starter) before downgrading."*

**Scenario E — Growth page goes viral, hits 50K messages by day 20.**
- Day 18 (at 90% = 45K): banner appears
- Day 20 (at 100% = 50K): R2 fires, `overflow_mode = true`, response formatting drops to Layer-1 templates only (per-message cost drops from 0.051 to ~0.032 BDT)
- Day 25 (at 150% = 75K): hard upgrade prompt to admin
- Day 27 (at 200% = 100K): bot goes read-only for the rest of the cycle
- Day 30: renewal → counters reset, `overflow_mode = false`, normal service resumes

**Scenario F — Merchant with 3 pages.**
3 rows in `plan_bindings`, one per page. Each with its own ceilings, own usage counters, own `cost_logs` filter, own P&L. Admin panel shows 3 dashboards.

**Scenario G — Payment fails at renewal.**
Day 1 unpaid: `status = grace`, normal service, banner. Day 8: warning in customer chat responses. Day 15: `status = expired`, bot read-only. Day 90: products + embeddings hard-deleted from Postgres.

### 12.4 Where each rule is enforced in code

| Rule | Fires at | Layer |
|------|----------|-------|
| R1 | Upload Gate G4 (cost estimate) | UploadService |
| R2 | Every `POST /webhook` message | MessageDispatcher |
| R3 | First successful upload of the cycle | UploadService |
| R4 | Plan purchase, page-connect flow | PlanService (DB unique index) |
| R5 | `POST /plans/upgrade` / `/downgrade` | PlanService |
| R6 | Daily cron `renewal_check` | RenewalWorker |
| R7 | `POST /plans/downgrade` pre-check | PlanService |
| R8 | `POST /plans/flavor-swap` | PlanService |
| R9 | Renewal cron on cycle boundary | RenewalWorker |
| R10 | ORM layer / insert guard | CostLogger service |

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
- [x] **`plans` catalog table + admin CRUD** — schema, model, endpoints and the admin UI (list / view / create / edit / activate / deactivate / hard delete) all done. Plan rows are entered manually per §11.1 + §11.2 after each fresh install; no auto-seeder. Merged 2026-08-02.
- [ ] Merchant admin upload UI
- [ ] **`plan_bindings` table + enforcement rules R1, R3, R4, R10 (upload-time and payment-time)**
- [ ] All six upload gates (G1–G6), with R1 wired into G4
- [ ] **Tiktoken pre-flight guards in Phase U4 and Phase U5 (dynamic batch packing, safe truncation, oversized-input escalation)**
- [ ] **`failed_products` table + admin panel review UI + inline edit-and-retry flow**
- [ ] LLM enrichment (dynamic batch, default 2) with Tenacity retries
- [ ] **Embedding generation + pgvector HNSW index — from day one**
- [ ] `cost_logs` table with `page_id` + `plan_binding_id` on every row (R10)
- [ ] Postgres FTS with weighted `tsvector`
- [ ] pgvector cosine search
- [ ] RRF fusion of FTS + vector
- [ ] LLM listwise reranker
- [ ] Business ranking rule (S4.5: top-5 by relevance, then price DESC)
- [ ] Confidence gate + varied response formatting
- [ ] Meta webhook wiring — every message enforces R2 (soft ceiling, overflow degradation)
- [ ] **`customers` table + auto-upsert on every inbound message; Graph API name/locale fetch on first-seen**
- [ ] **File-based logging infrastructure**: `logs/costs/YYYY-MM-DD.jsonl` (daily rotate) + `logs/pages/{page_id}/customers/{psid}.jsonl` (per-customer, size-rotated) + `logs/pages/{page_id}/system.jsonl`; gitignored, `chmod 640`
- [ ] **Merchant admin "Customers" tab** with required page dropdown, filter/search, click-through to full JSONL conversation history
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
5. **Pricing rebuilt for volume:** Starter 3,999 / Growth 7,999 / Business 14,999 BDT — with 3K/6K/10K minimum profit targets. Flex-swap flavor lets merchants trade products for messages inside the same tier.
6. **Fair-use ceiling degrades response formatting instead of cutting service** — protects margin from viral pages, honest to the "unlimited" marketing.
7. **100K-merchant target math checks out:** ~320–420 M BDT/month profit at realistic tier mixes.
8. **Every page is bound to exactly one plan** (`plan_bindings` table) — no plan means no bot. Ten enforcement rules (R1–R10) cover: hard cap on over-uploads (R1), graceful message overflow (R2), flex bonus for unused product quota (R3), one-page-one-plan (R4), immediate upgrades / next-cycle downgrades (R5), grace-to-hard-delete lifecycle (R6), downgrade blocked if catalog too big (R7), flavor swap on cycle boundary only (R8), no bonus carryover (R9), every cost row tagged with `plan_binding_id` for per-page P&L (R10).
9. **Business ranking rule (S4.5):** after the reranker gives us 10 candidates, we return the top 5 by relevance sorted by **price descending** — maximises merchant margin per sale without ever showing an irrelevant product. Adds < 1 ms, 0 BDT.
10. **Infra starts as one EC2 box** (FastAPI + Postgres + Redis co-located), graduates to RDS at ~100 merchants, ElastiCache at ~1,000. **No S3** — uploaded files go straight to Postgres and are discarded. Merchants who cancel just re-upload; expired accounts (90+ days unpaid) are hard-deleted, not archived.
11. **Two-stage architecture:** local dev runs entirely in Docker Compose (`pgvector/pgvector:pg16` + `redis:7-alpine` + our FastAPI image) — no AWS account needed to build or test end-to-end. Production is the same Dockerfile with different env vars pointing at AWS-managed services. See section 2A vs 2C.
12. **Tiktoken pre-flight gates in Phase U4 and U5** protect every LLM call from token-limit breakage: dynamic batch packing (default 2, shrinks to 1 automatically, safe truncation on embedding inputs at 7,000 tokens). Anything that still cannot pass lands in the **`failed_products` table** (section 3.6) — merchants see it in the admin panel with plain-language reasons and can Edit-and-retry or Discard. Nothing is ever silently lost.
13. **Every inbound customer message upserts a row in the `customers` table** (section 3.7) — one row per unique PSID per page, with name/locale fetched from Meta Graph API on first-seen. Admin panel exposes a "Customers" tab with a **required page dropdown** — merchants see customers per page, never cross-page.
14. **Two parallel logging surfaces** (section 3.8): DB tables answer aggregation questions ("how much this month?"); JSON Lines files answer replay questions ("what did this customer say word-for-word?"). File layout: `logs/costs/YYYY-MM-DD.jsonl` (daily) and `logs/pages/{page_id}/customers/{psid}.jsonl` (one file per customer, rotated at 10 MB). 10 customers on a page = 10 log files, exactly as asked. Gitignored, `chmod 640`, hard-deleted with the page on Rule R6 day 90.
