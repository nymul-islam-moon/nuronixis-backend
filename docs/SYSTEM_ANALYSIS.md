# CueBeeTest Backend — System Analysis & Recommendations

**Audit date:** 2026-07-26
**Goal:** serve the end customer the best possible way, then reduce cost without hurting that.
**Style rule for this doc:** keep it simple. Every recommendation is one checkbox — you tick what you want, and I'll implement all checked items in a second pass.

---

## 0 · Executive Summary

The system's core loop (webhook → intent → search → reply) is solid. The message pipeline is well-cached (Seed → IntentCache → Embedding cache → LLM), so ~70–75% of messages never hit the LLM. Product search uses a proper 4-layer cascade (exact → fuzzy → fulltext → semantic).

Weak spots are almost all **outside** the core loop:

1. **Dead code** — 3 near-duplicate `data_enrichment_*.py` files, `hybrid_search_production.py`, `main_search_integration.py`, stray root-level test file. Removing this costs zero and clears ~2000 lines of confusion.
2. **Subscription/activation flow** is admin-only but has two conflicting paths (`/admin/subscriptions/{id}/activate` vs `/admin/pages/{id}/llm/activate`). One sets expiry, the other doesn't. Needs to be one path.
3. **No customer-facing order-status query** — customers can't check where their order is. This is the biggest UX gap.
4. **Meta send has no retry** — one flaky network call and the customer never gets their confirmation.
5. **Rate-limiting missing** on login endpoints and per-PSID (spam prevention).
6. **HTTPS is off** at the nginx layer. Tokens and passwords are in plaintext over the wire.
7. **Backups don't exist** — `cuebee_db_volume` is one disk failure away from total loss.
8. **Silent errors** in Meta API helper (bare `except: pass`) — failures invisible.

Cost-wise: biggest lever is turning off paid LLM reranking by default and adding a small template FAQ for common business-info questions.

---

## 1 · How Data Actually Flows

### 1.1 · Big picture

```
Meta Messenger
      │
      ▼  (HTTPS webhook, signed with app_secret)
FastAPI /webhook (main.py)
      │  ▶ signature verify
      │  ▶ push RECENT_MESSAGES (in-memory ring, 200 items)
      │  ▶ background_task → process_messaging_event
      ▼
messenger.process_messaging_event
      │  ▶ _llm_gate_check (customer/page active? llm enabled? subscription valid? products exist?)
      │  ▶ ConversationSession upsert (get_or_update_session)
      │  ▶ if in checkout phase → _handle_checkout_flow
      │  ▶ else → classify_intent (see §4)
      │  ▶ dispatch by intent → generate reply
      │  ▶ send_text_message (httpx → Meta Send API)
      │  ▶ convo_log.record → logs/messages.jsonl
      ▼
Meta → delivers reply to end customer
```

### 1.2 · Where every piece of data physically lives

| Kind of data | Where it lives | Notes |
|---|---|---|
| Admin / customer / page accounts | Postgres tables `admins`, `customers`, `pages` | bcrypt-hashed passwords |
| Meta credentials | `pages.meta_*` columns | Never logged (except at startup by mistake — flagged below) |
| Business info shown to end customers | `business_profiles` (1-to-1 with page) | Refactored today: `delivery_charge_default` + `delivery_area_overrides` JSONB + `accepted_payment_methods` JSONB array + `cod_enabled` |
| Product catalog | `products` table | Each row has `embedding` (3072-dim), `enriched_metadata` (synonyms/translations), `attributes` (extra CSV cols) |
| Orders & cart | `carts`, `cart_items`, `orders`, `order_items` | Cart auto-purged 12h after last add; order has snapshot of product_name/price |
| End-customer profile | `customer_profiles` (per PSID+page) | Stores name/phone/address for checkout reuse, `trust_score` for auto-block |
| Session state | `conversation_sessions` (per PSID+page) | phase, last_intent, last_search_results, sticky preferred_language |
| Intent cache | `intent_cache` | Global; only NON-product intents cached; daily cleanup keeps table ≤ 100k rows |
| Seed phrases | `seed_phrases` | 17 hardcoded greetings/identity-probes; fuzzy pg_trgm match, threshold 0.35 |
| Garbage-word cache | `unrecognized_queries` | Single-word nonsense; unbounded (no cleanup — gap flagged) |
| Subscription lifecycle | `plans`, `llm_subscriptions`, `payments` | Snapshot pattern: subscription copies plan fields at creation |
| Admin audit trail | `admin_actions` | JSONB `action_details`; partial coverage (gaps flagged) |
| LLM cost & usage | `llm_usage_logs` | Unbounded (no cleanup — gap flagged) |
| Conversation transcript | `logs/messages.jsonl` (file) | One JSONL row per event; unbounded, gitignored |
| Product images | `media/` folder | **Currently unused** — attachments are refused with a text-only prompt (cost decision) |
| Embedding cache | In-process LRU (cache.py) | Per-customer, 1000 entries, TTL 24h |
| Secrets | `backend/.env` (never touched) | Admin creds, Meta app secret, page tokens, OpenAI keys |

---

## 2 · Every LLM Call Site (the cost map)

| # | Where | Model | Purpose | Cache in front? | Frequency |
|---|---|---|---|---|---|
| 1 | `intent.py:372` classify_intent Stage 2 | Azure gpt-4o | Intent classification (JSON out) | Seed → IntentCache exact → Embedding similarity → THEN LLM | ~25% of messages |
| 2 | `intent.py:668` generate_catalog_summary | Azure gpt-4o | 1-line shop summary after every upload | Written into `business_profiles.catalog_summary_*`, reused forever until next upload | 1× per upload job |
| 3 | `messenger.py:147` _answer_business_info_query | Azure gpt-4o | Answer business_info questions with BP context | **None** — paid every time | 3–5% of messages |
| 4 | `search.py:128` semantic layer | text-embedding-3-large | Query embedding | **None** in this path | Every product_search miss on exact/fuzzy/fulltext |
| 5 | `hybrid_search.py:171` dense search | text-embedding-3-large | Query embedding | ✅ `cache.get_cached_embedding` | Only if hybrid_search path is used |
| 6 | `paid_llm_reranking.py:100` rerank | gpt-4o | Rerank ambiguous top-N | None | Only when `ENABLE_PAID_LLM_RERANKING=true` AND top scores within 0.1 |
| 7 | `data_enrichment_merged.py` batch | gpt-4o | Normalize + enrich (synonyms, translations) per product | None (ingest is one-off) | 1× per batch of 5 products at upload time |
| 8 | `ingest.py:227` embed_texts | text-embedding-3-large | Product embeddings | None | 1× per product at upload |

**Median cost per user message:** ~$0.001–0.002 (usually 0 or 1 embedding + 0 or 1 gpt-4o call).
**Worst case:** ~$0.005 (Stage-2 LLM + business_info LLM + embedding).

### 2.1 · Where LLM is NOT called (good — keep it that way)

- Greetings (seed table + exact cache)
- Identity probes ("who are you?") — cached
- Off-topic ("what's the weather?") — cached
- Repeat business-info FAQ (currently NOT cached — see recommendation §8)
- Checkout flow form parsing — pure regex in `orders.try_parse_order_form`
- Followup resolution ("cheap one", "this one") — session memory, no LLM
- Direct product name match ("rice") — DB layer 1/2, no LLM

---

## 3 · Message Pipeline (blow-by-blow)

```
1. Webhook POST → HMAC verify → 200 OK returned immediately, real work backgrounded
2. process_messaging_event:
   a. _llm_gate_check: customer active? page active? llm_enabled? not expired?
      subscription active? products exist? → any NO = polite gate reply, stop.
   b. Get-or-create CustomerProfile (idempotent, handles concurrent-first-msg race)
   c. Attachments → treated as text-only prompt (no image storage, no vision LLM)
   d. If session.phase == "checkout" AND active draft order exists →
      _handle_checkout_flow (regex-parse Name/Phone/Address/TxnID) → done
   e. try_resolve_followup (session-memory shortcuts) → sometimes done, no LLM
   f. classify_intent cascade:
        Stage -1: SeedPhrase pg_trgm fuzzy    → 0 API cost
        Stage  0: IntentCache exact           → 0 API cost
        Stage  1: Embedding similarity ≥ 0.85 → 1 embedding call
        Stage  1.5: UnrecognizedQuery lookup  → 0 API cost
        Stage  2: gpt-4o classify (JSON out)  → 1 LLM call
        Result cached in IntentCache (only for non-product intents)
   g. Dispatch by intent:
        greeting/identity_probe/off_topic/switch_to_english → template
        business_info → LLM call with BP context
        catalog_overview → template + catalog_summary
        product_search → search.search_products (Layer 1-3 cascade)
        order_intent → _check_direct_product_match → cart create
        cart_modify → cart edit, no LLM
        checkout_intent → set phase=checkout, no LLM
   h. send_text_message (httpx → Meta) → no retry, no queue
   i. convo_log.record_outbound → append to messages.jsonl
```

**Weak points in this pipeline:**
- Step h has no retry — one 500 from Meta and the reply is lost forever.
- Step g `business_info` LLM never hits a cache — repeat questions cost every time.
- Step d has no dead-hand — if a customer starts checkout and disappears, the phase stays "checkout" until the 12h cart TTL.

---

## 4 · Product Search Path

```
1. Layer 1: exact product_name match (case-insensitive) → score 1.0
2. Layer 2: pg_trgm similarity > 0.35 → score = similarity value
3. Layer 2.5: Postgres full-text search on `search_text` → score 0.75
4. Layer 3: pgvector cosine on `embedding` ≥ threshold (0.30 single-word / 0.40 multi-word) → score = 1 - distance
5. Tie-break tier:
   - ≥2 close results (within 0.1 margin) → "choose" (ask customer to pick)
   - 1 above threshold → "found"
   - 0 → "none" (upsell catalog summary or category)
```

**Cache/state:** last search results go into `conversation_sessions.last_search_results` so followups like "the cheap one" or "the second one" don't re-search.

**Layer 3 now has an embedding cache** — `cache.get/set_cached_embedding` is checked before calling OpenAI. Repeated queries (same expanded text) skip the API call entirely. HNSW ef_search widened to 100 for accurate ANN results on small catalogs.

**Single search module** — `hybrid_search.py` and `hybrid_search_production.py` deleted 2026-07-26. `search.py` serves both the chat pipeline (`messenger.py`) and the operator search endpoint (`/page/search`).

---

## 5 · API Surface Summary

**Admin** (25+ endpoints): customer/page CRUD, plan/subscription/payment CRUD, LLM activate/deactivate, audit log, upload endpoints, verify-meta, reset-all.

**Page** (~20 endpoints): login, me, business-info (GET/PUT), messages (in-memory), orders (list/confirm/spam/block/delete), customer-profiles, cart, products (CRUD + price/stock), search, inventory snapshot, cache stats, truncate.

**Customer** (`/api/*`): login, dashboard, settings, self-truncate. Product upload is admin-only currently.

**Public/webhook**: `/health`, `/webhook` GET (verify), `/webhook` POST (message ingest), `/api/product-schema-template`.

**Known issues (details in §8):**
- Two LLM-activation paths exist (`/admin/subscriptions/{id}/activate` vs `/admin/pages/{id}/llm/activate`) — the second one sets no expiry.
- No customer/page-side "request activation" — admin has to know to push.
- Page operator has no visibility into subscription expiry.
- `/api/inventory/adjust/{product_id}` requires admin auth (looks like a copy-paste bug; should be customer or page).
- Login endpoints have no rate limiting.

---

## 6 · Storage / Data Hygiene Concerns

| Problem | Where | Impact |
|---|---|---|
| Unbounded growth: `llm_usage_logs` | Postgres | Billing queries slow after millions of rows |
| Unbounded growth: `unrecognized_queries` | Postgres | Small but never cleaned |
| Unbounded growth: `logs/messages.jsonl` | Disk | Disk exhaustion on long-running deployments |
| Missing composite index | `orders(customer_profile_id, status)` | Cart-recovery queries |
| Missing composite index | `llm_usage_logs(page_id, year_month DESC)` | Billing dashboards |
| Missing composite index | `products(customer_id, created_at DESC)` | Admin product list |
| PSIDs written in plaintext to messages.jsonl | `logs/` | Not a hard problem but worth mask option |

---

## 7 · What Data Ends Up in Which Table (short reference)

```
Postgres tables:
├─ admins                 · admin accounts
├─ customers              · shop-owner accounts
├─ pages                  · Meta pages, LLM state, expiry
├─ business_profiles      · address, delivery, cod, payment methods (1:1 pages)
├─ plans                  · subscription templates
├─ llm_subscriptions      · lifecycle + snapshot of plan
├─ payments               · manual cash-flow entries
├─ llm_usage_logs         · per-page per-month usage
├─ admin_actions          · audit trail
├─ products               · catalog + embedding
├─ upload_jobs            · async CSV ingest status
├─ seed_phrases           · fuzzy-match greetings
├─ intent_cache           · non-product intent classifications
├─ unrecognized_queries   · single-word garbage
├─ conversation_sessions  · per (PSID, page) phase + memory
├─ customer_profiles      · per (page, PSID) end-customer info
├─ carts + cart_items     · active shopping cart
└─ orders + order_items   · finalized orders

Files & memory:
├─ logs/messages.jsonl    · every inbound/outbound message + LLM cost
├─ media/                 · unused (attachments refused)
├─ RECENT_MESSAGES        · in-memory ring for page /messages endpoint
└─ embedding cache        · in-memory LRU per customer
```

---

# 8 · Recommendations (check what you want, I'll implement all checked)

Each item is: **title — why — what changes**. Tick with an `x` inside the brackets. Leave unchecked to skip.

## 8.A · REMOVE (dead code / duplication / noise) — ALL DONE ✅

- [x] **Delete `app/data_enrichment.py`** — was imported by `ingest.py:enrich_batch` which was dead (only called from `services/product_upload_service.py`, never wired to any endpoint). Removed `enrich_batch` function + import from `ingest.py`, then deleted file. **Done 2026-07-26.**
- [x] **Delete `app/data_enrichment_production.py`** — never imported anywhere. Deleted. **Done 2026-07-26.**
- [x] **Delete `app/hybrid_search_production.py`** — never imported anywhere. Deleted. **Done 2026-07-26.**
- [x] **Delete `app/main_search_integration.py`** — abandoned refactor, no live imports. Deleted. **Done 2026-07-26.**
- [x] **Delete `test_business_info_refactor.py`** in project root — stray one-off script. Deleted. **Done 2026-07-26.**
- [x] **Delete `app/storage.py`** + image artifacts in `media/` — `storage.py` was never imported anywhere. Deleted. Media subdirs (`27289540357383236/`, `TEST_PSID_IMG/`) are root-owned (written by Docker) and need `sudo rm` or a docker exec to clean. **Done 2026-07-26.**
- [x] **Delete `app/routers/dependencies.py`** — DI container, never imported by any live router. Deleted. **Done 2026-07-26.**
- [x] **Consolidate `search.py` + delete `hybrid_search.py`** — Ported embedding cache (`cache.get/set_cached_embedding`), HNSW ef_search setting, and cost logging into `search.py` Layer 3. Re-wired `page.py /page/search` to call `search.search_products()`. Removed `hybrid_search` import from `main.py` and `page.py`. Deleted `hybrid_search.py` (~560 lines). RRF fusion and HuggingFace cross-encoder dropped (`HF_INFERENCE_API_KEY` not set → gracefully degraded to nothing; `_get_cross_encoder_client()` was referenced at line 559 but didn't exist → would have crashed in production). **Done 2026-07-26.**
- [x] **Remove `app/paid_llm_reranking.py`** — sole caller was `hybrid_search.py` (now deleted). Deleted. **Done 2026-07-26.**

## 8.B · SIMPLIFY / IMPROVE (fix things that already exist)

- [ ] **One activation path, not two.** Remove `POST /admin/pages/{id}/llm/activate` (the direct-flip endpoint). Force all LLM activation through `POST /admin/subscriptions/{id}/activate` which properly checks prerequisites and sets `expires_at`. Direct-flip is a foot-gun (leaves LLM on forever with no billing).
- [ ] **Enforce the full activation prereq chain** (customer → page → plan → subscription → payment → business_profile filled → Meta live-check). Was covered in earlier plan; still to-do.
- [ ] **Add per-PSID rate limit** — 5 messages/min from a single PSID auto-pauses the bot for that user (already have `customer_profile.trust_score`; just needs a per-PSID counter tied to it).
- [ ] **Retry on Meta send failure** — wrap `send_text_message` with 3 attempts + exponential backoff (200ms, 800ms, 2000ms). One reply loss = one broken order today.
- [ ] **Cache business-info answers** — the LLM at `messenger.py:147` is called every time. Cache per-page by normalized question text; TTL until business_profile.updated_at changes. Saves ~$0.001-0.002 per repeat question.
- [ ] **Fix silent errors in `meta_utils.py:73,87,94`** — bare `except: pass` masks Meta failures. Replace with narrow `except httpx.HTTPStatusError as e:` and log with reason.
- [ ] **Log the events that matter** — order confirmed, LLM activated, payment recorded, page verified-meta result. Currently stdout-only or no log at all.
- [ ] **Rate-limit login endpoints** — `/admin/login`, `/api/login`, `/page/login` all currently unlimited. Add slowapi limits (5 attempts / 5 min per IP).
- [ ] **Rate-limit webhook processing** — `/webhook` accepts unlimited events. Add IP-based ceiling on webhook receive so a broken/malicious source can't burn LLM budget.
- [ ] **Fix `/api/inventory/adjust/{product_id}`** — currently gated by admin auth but sits in the customer namespace. Move to `/page/inventory/adjust/{product_id}` with page auth.
- [ ] **Reduce JWT expiry from 24h to 4h** — big blast radius today if a token leaks.
- [ ] **Auto-expire stale checkout phase** — if session.phase="checkout" but last_message_at > 30min ago, snap back to "discovery" instead of trapping them until 12h cart TTL.
- [ ] **Redact PSIDs in `messages.jsonl`** — keep the first 6 chars + hash the rest. Enough for tracing, less PII exposure.

## 8.C · ADD (missing capabilities you actually need)

- [ ] **Customer order-status query flow** — customer sends "order id 1234" or "where is my order?" → bot looks up by phone/PSID → replies with status. Biggest customer-facing UX gap right now.
- [ ] **Human handoff / escalation** — customer types "human"/"এজেন্ট"/"talk to owner" → set `conversation_sessions.needs_human=true`, stop bot replies, page operator sees flagged conversations. Simple boolean; no complex routing.
- [ ] **Real health check** — `/health` currently just returns `{"status":"ok"}`. Extend to test DB roundtrip, OpenAI API key validity, Meta graph reachable. Return 503 if any fail so docker/nginx can auto-restart.
- [ ] **Structured stage logging to `backend/logs/`** — per your earlier plan: admin login, customer/page/plan/subscription/payment ops, business info fills, Meta verify, LLM activation. Overview only, not per-row. Messages stay in `messages.jsonl`.
- [ ] **Cleanup jobs for unbounded tables** —
  - `llm_usage_logs`: partition by year_month OR delete rows > 2 years old.
  - `unrecognized_queries`: delete rows with hit_count=1 and created > 180 days ago.
  - `messages.jsonl`: daily rotation with gzip (`logs/messages-YYYY-MM-DD.jsonl.gz`).
- [ ] **Composite indexes** on hot paths:
  - `orders(customer_profile_id, status)`
  - `llm_usage_logs(page_id, year_month DESC)`
  - `products(customer_id, created_at DESC)`
- [ ] **Docker healthchecks + resource limits** in `docker-compose.yml`. Auto-restart on failure; prevent one runaway container from eating the host.
- [ ] **`pg_dump` daily cron** into `backups/` folder — even a single-node backup beats none. Add restore-test script alongside.
- [ ] **Non-root user in Dockerfile** — `RUN useradd -m app && USER app` before `CMD`.
- [ ] **HTTPS at nginx** — Let's Encrypt + auto-renew. Passwords and tokens are in the clear today.
- [ ] **Nginx timeouts + rate-limit zone** — LLM calls can take 15+ seconds; nginx defaults will kill them. Add `proxy_read_timeout 300s` and a per-IP request limit.

## 8.D · COST REDUCTION (only after §8.C is in place)

- [ ] **`ENABLE_PAID_LLM_RERANKING=false` by default** — it fires only on ambiguous searches but adds cost every time it fires. Turn off unless you have proof it's improving results.
- [ ] **Cache business-info answers** (also listed in 8.B) — biggest cheap win here.
- [ ] **Downgrade intent classification to `gpt-4o-mini`** — the JSON classification task is simple; mini handles it fine and costs ~15× less. Keep gpt-4o only for business_info and product enrichment. Requires eval on a sample first — I can run it on your test file.
- [ ] **Downgrade query embedding to `text-embedding-3-small`** (1536-dim) — big index change (product embeddings must match), so this is a "wipe and re-embed" operation. Cuts embedding cost roughly in half. Only worth it if catalog size stays large.
- [ ] **Batch embedding cache** — currently in-memory + per-customer + not persistent. Move to Postgres or Redis so restarts don't nuke it.
- [ ] **Skip Stage-2 LLM classification when embedding similarity ≥ 0.75** (currently threshold is 0.85). Trade a slight accuracy cost for skipping ~5% more LLM calls. Requires testing on the Q&A file.

## 8.E · SECURITY

- [ ] **Verify `.env` is `.gitignore`d** — this has been the source of past incidents (see memory: 2026-07-25 event).
- [ ] **Stop echoing admin password at startup** — `main.py` logs the plaintext admin password on boot. Remove.
- [ ] **Add `is_active` flag on admins** — right now only email existence is checked; can't temporarily disable an admin without deleting.
- [ ] **Log failed logins** — no audit trail today; blind to brute-force attempts.
- [ ] **Webhook idempotency** — Meta retries the same event on network error. Add an `event_id` dedup check before processing so no duplicate orders.
- [ ] **Don't leak Meta error detail** — page-registration errors currently forward Meta's error text to the caller. Log full detail, return generic "verification failed" to caller.

## 8.F · TESTING (so future changes don't break the pipeline)

- [ ] **Add pytest for classify_intent cascade** — one test per stage: seed hit, exact cache hit, embedding hit, LLM stage. Use monkeypatch on the OpenAI client.
- [ ] **Add pytest for search cascade** — feed known products, assert L1/L2/L3 pick the right one.
- [ ] **Add pytest for checkout state machine** — draft → pending → confirmed transitions, cancel flow, stock deduction race.
- [ ] **Add pytest for LLM activation prereq chain** — every gate should fail cleanly with the right error message when its prereq is missing.
- [ ] **Add CI run of test_messages.csv** — feed the 1000-query file through a simulated messenger event once per commit, compare to expected answers.

## 8.G · DEVELOPER UX

- [ ] **Delete `scripts/reset-admin-tables.sh`** if not used, or document it in CLAUDE.md if it is.
- [ ] **One-command dev bootstrap** — a `make setup` (or `bin/setup`) that does volume wipe + compose up + wait-for-DB + admin seed. Right now this is spread across muscle memory.
- [ ] **Move settings.py hard-defaults to `.env.example`** — new dev environments have no reference for what env vars exist.
- [ ] **Document the intent cascade in `CLAUDE.md`** — 5 files talk about it, none authoritatively.

---

# 9 · What NOT to Do (things I recommend AGAINST)

These are common suggestions that would make the system more complex without proportional benefit. Included so you can see what I considered and rejected.

- ❌ **Adding Redis just for the intent cache.** Current in-Postgres cache with daily cleanup is fine and simpler.
- ❌ **Switching intent classification to a fine-tuned model.** The prompt + JSON schema approach is transparent, debuggable, and cheap enough after caching. Fine-tuning adds ops burden for marginal gains.
- ❌ **Full observability stack (Grafana/Prometheus).** For your size, structured logs + `docker logs` is enough. Add metrics only when logs stop being enough.
- ❌ **Message queue (RabbitMQ/Kafka) for webhook processing.** FastAPI `BackgroundTasks` is fine at your volume. Add a queue only when you actually see webhook backpressure.
- ❌ **Multi-tenant billing engine.** Your current admin-manual-payment flow is simple and works. Automating payments is a big project; skip until it's the actual bottleneck.
- ❌ **Rewriting to async everywhere.** Most of your code is already sync SQLAlchemy; converting is a large refactor for small gains.
- ❌ **A conversational-memory model (long-term customer memory across sessions).** Adds cost and complexity; your `customer_profiles` table already saves the important stuff (name, phone, address, orders).

---

# 10 · How to Use This File

1. Read every checkbox in §8. Tick the ones you want.
2. Tell me: "read the analysis file and implement all checked items."
3. I'll implement them section by section per your incremental workflow — one section at a time, you test each, then say "go for next."

Anything in §9 you disagree with — tell me and I'll add it as an option in §8.
