# Nuronixis — Message-to-Response Flow

Every user message passes through a fixed sequence of gates before a reply is
sent. Each section below covers exactly one step.

Replies are always Bangla (per `CLAUDE.md`) — no language switching, no
`preferred_language`. See commit history for the retired flags
(`SEARCH_HYBRID_ENABLED`, `QUERY_REWRITER_ENABLED`, `off_topic` intent, the
weekly subscription lifecycle scheduler).

---

## Section 1 — Webhook Entry Point

**File:** `app/modules/bot/services/messenger.py` · `process_messaging_event(event, page_id)`

Facebook POSTs a JSON payload to `/webhook`. The router extracts the event
and calls `process_messaging_event`. The first two things checked:

1. `sender_psid` must be present in `event["sender"]["id"]` — if missing, drop silently.
2. `message.get("is_echo")` must be False — Facebook echoes the bot's own
   outbound messages back through the webhook; these are skipped immediately.

A `SessionLocal()` database connection is opened and stays open for the
entire request.

---

## Section 2 — Page Lookup

**File:** `messenger.py` · `page_service.get_page_by_meta_id(db, page_id)`

Looks up the `Page` row by the Meta page ID from the webhook URL. If no row
exists, the message is logged as "Unregistered page_id" and dropped. On
success, `page.meta_page_access_token` is extracted (used for every outbound
Messenger call), then `convo_log.start_event(...)` opens the inbound log
entry.

---

## Section 3 — LLM Gate Check

**File:** `messenger.py` · `_llm_gate_check(db, page)`

Reads a Redis-cached snapshot of `PageAccount` (`app/integrations/subscription_cache.py`) so the hot path skips Postgres. Two conditions:

1. `llm_activation_service.is_llm_active(db, page.id)` — admin hard-disable per page → `"llm_disabled"`.
2. Subscription state on the snapshot: `None` snapshot / `inactive` / `halted` / `grace`.

**Inline transitions (no scheduler dependency — A5):**
- If `server_paid_until` has passed, the gate flips the persisted row to `GRACE` inline, disables `page.llm_enabled`, commits, invalidates the Redis snapshot.
- If the row is already in `GRACE` and the grace window has fully expired, `_hard_delete_if_grace_expired` runs `hard_delete_repo.wipe_for_page` inline, invalidates the snapshot, and the reply is served as `subscription_inactive`.

On block: `_gated_reply_for(db, page, gate_reason)` returns the right Bangla message (halt / grace with days-remaining / gated-generic). On pass: `log_cost(...)` records the anchor cost per message.

---

## Section 4 — Direct Product Resolver (URL Path)

**File:** `messenger.py` · `_collect_urls`, `_reply_with_direct_product`

`_collect_urls` scans both the message text and any link-preview attachments for `http(s)://` URLs. For each URL, `product_repo.find_by_post_link_for_page(db, page.id, url)` queries the DB.

- **Match found:** `_reply_with_direct_product(...)` runs — sets `last_search_results`, checks the wishlist (if the product is already in cart, replies with current cart state + `Name (N)` hints instead of a duplicate product card), sends the reply, returns.
- **No match for any URL:** replies with a "not in this page's catalog" message plus the page URL when available.

Same helper is reused by Section 15 (direct name path) so cart-aware behavior stays consistent.

---

## Section 5 — Attachment Redirect

**File:** `messenger.py` · attachment branch

If `message.get("attachments")` is truthy (and no URL matched in Section 4), the bot sends `ATTACHMENT_REDIRECT_REPLY` (Bangla-only, A1) once per attachment. Attachments are not downloaded or stored.

---

## Section 6 — Order Form Parser

**File:** `messenger.py` · order-form block · **service:** `orders.try_parse_order_form(text)`, `orders.invalid_phone_fields(parsed)`

Runs **before** intent classification. `try_parse_order_form` line-parses the customer's checkout reply into `{customer_name, phone, address, payer_phone, transaction_id}`. Phone fields are auto-normalized (spaces/dashes/plus/parens stripped) via `_normalize_phone`.

Form-signal gate: at least one of `transaction_id`, `payer_phone`, or `address` must be present. Otherwise not a form reply — fall through.

When it IS a form:

1. **Phone validation (D2):** `orders.invalid_phone_fields(parsed)` returns any phone field whose normalized value isn't exactly 11 digits. If non-empty, reply with a targeted "phone must be 11 digits" message + blank form template. Return.
2. **Missing fields:** any of `REQUIRED_FORM_FIELDS` empty → reply listing missing fields + blank form. Return.
3. **Idempotency:** `orders.find_by_txn(db, page.id, psid, txn)` — same `(page, psid, txn)` → "already received" reply. Return.
4. **Empty-cart guard (D3):** `_get_cart(session_row)` empty at form-submit time → `EMPTY_CART_REPLY_ON_FORM`. Return.
5. **Order creation:** `Order` + `OrderItem` rows built from the cart (never `last_search_results` — that fallback was removed in D3). `db.commit()`; on `IntegrityError` (concurrent duplicate txn) → rollback + "already received".
6. **On success:** `_clear_cart(...)`, `order_lookup_cache.invalidate_for_psid(page.id, psid)` (C1), reply with the 11-digit order code + 24-hour confirmation.

---

## Section 7 — Query Rewriter

**File:** `messenger.py` · rewriter block · **service:** `query_rewriter.rewrite_query`

Always runs (A4 removed the `QUERY_REWRITER_ENABLED` flag). Internal skip conditions in `query_rewriter._should_rewrite` mean no LLM cost when there's nothing to resolve (no prior context, single word already unambiguous). Sets `text_for_search` for everything downstream.

Regardless of whether the rewriter fired: the current inbound turn is appended to `session_row.recent_turns` (capped at last 3) for Stage 2 LLM context.

---

## Section 8 — Session Follow-Up Resolution

**File:** `intent.py` · `try_resolve_followup(db, sender_psid, page.id, text_for_search)`

Runs before intent classification. Checks `session_row.last_search_results` and resolves cheap / expensive / ordinal / reference follow-ups WITHOUT an LLM call:

| Trigger words | Action |
|---|---|
| "cheap", "cheapest", "সস্তা", "budget" | Sort by effective price ascending → return `[0]` |
| "expensive", "costly", "দামি", "premium" | Sort descending → return `[0]` |
| "first one", "প্রথমটা" | `last_search_results[0]` |
| "second one", "দ্বিতীয়টা" | `last_search_results[1]` |
| "last one", "শেষটা" | `last_search_results[-1]` |
| "this one", "এটা", "ওটা" | `last_search_results[0]` (only if exactly 1 item) |

Returns `None` if empty or unmatched. On match: builds a product card and returns.

---

## Section 9 — (retired)

The `Add Wishlist` phrase handler was removed. The only way to mutate the cart is now `ProductName (N)` (Section 13) — more precise (names the product, sets quantity in one shot) and every product-card reply advertises the exact copy-paste string using the product's real name.

---

## Payment-form pre-fill (returning customers)

`_payment_form_lines(db, page_id, sender_psid)` builds the `(header, body)` pair used by Sections 10 and 17. Reads `customer_checkout_info_repo.get_for_psid`. If the customer has any prior CONFIRMED order on this page, the body is pre-filled with their saved name / phone / address / payer phone and the header switches from "কপি করে পূরণ করে পাঠান" to a "review, tweak, add transaction id" tone. First-time customers get the original blank template. `order_review.approve_for_page` upserts the row on every approval so the latest approved order's fields become the current pre-fill values.

---

## Section 10 — "Place Order" Command

**File:** `messenger.py` · `_PLACE_ORDER_RE = r"\bplace\s+order\b"` (case-insensitive)

Reads `_po_cart = _get_cart(_po_row)`.

- **Empty-cart nudge:** if cart is empty, `_empty_cart_reply_for(session_row)` re-serves the last shown product with an add-to-cart hint (`{name} (1)`) — same template as a single-product search reply. Falls back to a generic prompt only when nothing has been shown yet. No order is placed until the cart is non-empty (D3 still holds).
- **Pending-order reminder:** if the most recent order is `AWAITING_ADMIN_REVIEW`, prepends a warning block.
- **No payment methods:** "not ready to take orders" reply.
- **Otherwise:** build the payment form — wishlist summary with per-item subtotals, COD branching (advance-due-only vs advance-due-full), area-override list, payment method numbers, blank form template.

---

## Section 11 — Budget Follow-Up

**File:** `messenger.py` · budget block

`extract_price_constraints(text)` extracts `min_price` / `max_price`. `_is_pure_price_message` fires only when the message has price tokens **and** no product words after stripping filler ("budget", "under", "taka"). Messages like "tea between 400 to 500" fall through to normal classification.

When triggered with a non-empty `last_search_results`:
- Derives a re-search query from the first 3 shown product names.
- Calls `search.search_products(...)` with the price constraints.
- Tier sub-branches: `choose` uses `_sort_choose_results` (D4) — headers switch to "🔥 বেশি বিক্রি হচ্ছে" when any candidate has confirmed sales, otherwise price-asc fallback. `found` / `similar` show a product card with budget header. Otherwise "নেই" reply.

---

## Section 12 — Unified 11-Digit Lookup (C1)

**File:** `messenger.py` · lookup block · **cache:** `app/integrations/order_lookup_cache.py` · **repo:** `orders_repo.find_by_code_or_phone`

`_ORDER_CODE_RE = r"\b(\d{11})\b"` finds every 11-digit token. For each candidate:

1. `order_lookup_cache.get(page.id, psid, token)` — Redis hit → send cached reply, return.
2. `orders_repo.find_by_code_or_phone(db, page.id, psid, token)` — single SQL that ORs `order_code`, `customer_phone`, `payer_phone`, scoped to (page, psid). Most-recent match wins on collisions.
3. On hit: `_format_order_status_reply(order)`, cache the reply, send, return.
4. On miss: continue to next candidate.

Luhn validation is used only at code **generation** (`order_code_util.generate`) so we don't mint colliding codes — no longer a gate on input. Cache invalidated on order create + `approve_for_page` + `reject_for_page`.

The old LLM `order_status_inquiry` shortcut was removed — that intent now replies asking for the 11-digit token so it funnels through this path.

---

## Section 13 — Stage 0a: Wishlist Quantity Update / Add (`ProductName (N)`)

**File:** `messenger.py` · qty block · `_WISHLIST_QTY_RE = r"^(.+?)\s*\((\d+)\)\s*$"` (per line)

Handles `ProductName (N)` per line. For each match `(name, qty)`:

- Fuzzy-match against cart (exact → substring → SequenceMatcher, ≥ 0.75).
- **Match + qty > 0:** update `c["qty"]`.
- **Match + qty == 0:** remove item.
- **No cart match + qty > 0:** search catalog, filter by ≥ 0.65 fuzzy ratio.
  - Multiple close matches → reply asking for a more specific name. Return.
  - Exactly 1 → add at qty N.
  - 0 → "পাওয়া যায়নি…" reply. Return.
- **No cart match + qty == 0:** "এই পণ্যটি আপনার উইশলিস্টে নেই।" Return.

On success: `_save_cart` (write-through Redis mirror via C2), reply with updated wishlist summary. Cart-emptied path sends a distinct "removed" reply.

---

## Section 14 — Stage 0b: Pure Digit Guard

**File:** `messenger.py` · `r'^\s*\d+\s*$'`

Any message that's only digits and did NOT match an order lookup in Section 12 hits a neutral reply: "এই ১১-সংখ্যার নম্বরে কোনো অর্ডার পাইনি…" (C1 wording). Prevents `order_intent` from treating a bare number as a quantity.

---

## Section 15 — Direct Product Resolver (Exact Name — B1)

**File:** `messenger.py` · direct-name block · **repo:** `product_repo.get_by_name_for_page`

Runs right before intent classification. If `text_for_search` is a single-line string of 3-120 characters that exact-matches (case-insensitive) a live product on this page, delegates to the shared `_reply_with_direct_product` helper (same as Section 4). Skips LLM classification + the whole cascade.

---

## Section 16 — Intent Classification

**File:** `intent.py` · `classify_intent(db, text, recent_turns=None)`

Two stages:

**Stage -1 — Seed table (pg_trgm, threshold 0.35):** `seed_phrase_repo.find_best_fuzzy_match`. 17 hardcoded phrases: 10 greetings, 7 identity probes (A1 removed the 8 `switch_to_english` entries; A6 confirmed no further pruning). On match → returns `{intent, cached_reply, source: "seed_table"}`.

**Stage 1 — Cache lookup (B3 collapsed):** `_lookup_intent_cache(db, normalized, is_single_word)` returns `(hit_dict, query_vector)`. Three sub-checks in order:

- (a) `IntentCache.query_text` exact string equality
- (b) `IntentCache.query_embedding` cosine ≥ `EMBEDDING_CACHE_THRESHOLD` (0.85) — computes the embedding, returns it in the tuple even on miss so Stage 2 can reuse
- (c) `UnrecognizedQuery.query_text` exact equality (single-word only)

Retired-intent rows (intent not in `VALID_INTENTS`) are self-deleted on read.

**Stage 2 — LLM (gpt-4o, temperature 0.2):**
- Single-word inputs are wrapped as `"do you have {word}?"` for the LLM only.
- Up to 3 recent turns from `session_row.recent_turns` prepended as context.
- Valid intents (A3 removed `off_topic`): `greeting`, `identity_probe`, `business_info`, `catalog_overview`, `product_search`, `order_intent`, `checkout_intent`, `complaint`, `show_previous`, `order_status_inquiry`, `unrecognized`. Note `switch_to_english` was removed by A1.
- Non-product / non-order results are cached in `IntentCache` with the query_vector; `unrecognized` goes to `UnrecognizedQuery`.
- `CircuitOpenError` → `intent="system_backoff"`. Other exceptions → fallback to `product_search`.

---

## Section 17 — Intent → Handler Routing

**File:** `messenger.py` · routing block

Before the elif chain, a pre-classification guard demotes `order_intent → product_search` (D1) — the cart is only ever mutated by the explicit `Add Wishlist` phrase (Section 9) or `Name (N)` syntax (Section 13). "i want to buy X" now shows the product card with hints, no silent add.

| Intent | Handler |
|---|---|
| `greeting` | New session: catalog summary + help menu. Repeat: brief "যা কিছু চাচ্ছেন বলুন" |
| `identity_probe` | Seed-table cached reply (bot-deflection) |
| `business_info` | `_answer_business_info_query(page, text)` — second LLM call (gpt-4o-mini, T=0.3) using the page's `BusinessProfile` JSON as context |
| `catalog_overview` | `_get_catalog_summary(db, page.id)` |
| `complaint` | Sincere apology + offer to help |
| `order_status_inquiry` | Now replies asking for the 11-digit order id or phone (C1 removed the "recent order" shortcut) |
| `show_previous` | Re-emit `last_search_results` |
| `unrecognized` | Catalog summary with "আমি ঠিক বুঝতে পারলাম না" header |
| `system_backoff` | "একটু ব্যস্ত আছি" — circuit breaker reply |
| `checkout_intent` | Same as Section 10 (Place Order) — pending reminder, empty-cart strict reject, COD branching, payment form |
| `product_search` | → Wishlist-first check (Section 18), then search cascade (Sections 19-27) |

---

## Section 18 — Wishlist-First Check (C4)

**File:** `messenger.py` · top of `product_search` branch · helper `_wishlist_fuzzy_match`

Before hitting the cascade: reads the cart via `wishlist_cache.get(page.id, sender_psid)` (Redis, C2 mirror) with a DB fallback via the already-loaded session row. `_wishlist_fuzzy_match(cart, search_query, threshold=0.75)` — exact substring or SequenceMatcher.

On hit: replies "এই পণ্যটি ইতিমধ্যে আপনার উইশলিস্টে আছে (×qty)" plus `Name (N)` change / remove hints and `Place Order` prompt. Zero DB (with cache), zero LLM. Return.

---

## Section 19 — Search Cascade: Entry + Cache Check

**File:** `app/modules/catalog/services/search/cascade.py` · `search_products()`

`search_products(db, page_id, query, category, limit=6)` is the public entry.

- **Search result cache (C1):** if `SEARCH_RESULT_CACHE_ENABLED=True`, keyed by `(query, category, min_price, max_price)`. Hit → return.
- **Query expansion (B2 flag — separate from B2 wishlist collapse):** `query_expansion.expand_query_cached(query)` when `SEARCH_PRE_EXPAND_ENABLED=True`. Expanded keywords are merged into `query_words` for Layers 1.5 and 2.5.
- Every search logs a `product_search_decision` row for analytics.

A2 removed the parallel `hybrid_search` short-circuit — the cascade is strictly sequential now.

---

## Section 20 — Layer 1: Exact Match

**Repo:** `product_search_repo.find_exact`

Case-insensitive equality on `product_name`, `enriched_metadata.name_bn`, and `enriched_metadata.name_banglish`. Score = 1.0. `_resolve_tier` → `found` or `choose` (if multiple products share the exact name).

---

## Section 21 — Layer 1.5: Keyword Contains

**Repo:** `product_search_repo.find_keyword_contains`

`query_words` = tokens ≥ 3 chars, minus stopwords, optionally merged with B2 expansion keywords. Word-boundary regex on `product_name`, `category`, and `semantic_text`. Over-fetches `limit × 3` for reranking.

Rerank by `_score_keyword_match`: name/category hits weighted 3× vs. semantic_text hits. Threshold `_KEYWORD_SEMANTIC_MIN = 0.34` — a top hit that only matched via `semantic_text` (0.33) falls through so "computer" doesn't return shampoo just because "computer" appeared in a shampoo's LLM-enriched blurb.

---

## Section 22 — Layer 2: Fuzzy (pg_trgm)

**Repo:** `product_search_repo.find_fuzzy` (threshold 0.35)

`word_similarity(query, product_name)`. Post-SQL: `_is_genuine_fuzzy_match` rejects matches where the matched product word is < 65% the length of the query word.

---

## Section 23 — Layer 2.5: Fulltext

**Repo:** `product_search_repo.find_fulltext`

Postgres `plainto_tsquery` + `@@` on the `ts_vector` built from `semantic_text`. When `SEARCH_PRE_EXPAND_ENABLED=True`, uses expanded text as the query. Same 0.34 keyword-score gate as Layer 1.5. On pass, fixed score 0.75 before `_resolve_tier`.

---

## Section 24 — Layer 2.7: Type Synonyms

**Repo:** `product_search_repo.find_by_type_synonyms`

Only fires when `len(single_word_nouns) <= 2` — short/vague queries. GIN overlap on `product_type_synonyms`. Hits score 0.85. Empty result sets `catalog_type_miss=True` for Layer 3's type gate.

---

## Section 25 — Layer 3: Adaptive Multi-Vector

**Service:** `adaptive_search.multi_vector_search`

Weighted RRF over four signals: identity, semantic, fulltext, keyword. Returns `SearchHit` objects with `combined_score`.

**Type gate (A1 flag — separate from A1 language cleanup):** if the query has nouns and the top hit's `product_type_synonyms` don't overlap those nouns:

1. `catalog_type_miss=True` → hard reject regardless of `SEARCH_TYPE_GATE_MODE` → `tier="none"`.
2. `"penalty"` mode: subtract `_SYNONYM_GATE_PENALTY = 0.15`. Skip penalty for descriptive use-case queries (> 5 tokens). If score < 0.30, → `tier="none"`.
3. `"hard"` mode: reject → `tier="none"`.
4. No synonyms at all → no penalty.

---

## Section 26 — Tier Resolution

**File:** `cascade.py` · `_resolve_tier` (layers 1-2.7) and `_resolve_multi_vector_hits` (layer 3)

`_resolve_tier`: within `CLOSE_SCORE_MARGIN = 0.1` of the top → `choose`, single close → `found` (or `similar` for fuzzy).

`_resolve_multi_vector_hits`: `≥ 0.65` + ≥ 2 close → `choose`; `≥ 0.70` → `found`; `< 0.70` → `similar`.

---

## Section 27 — Reply Building by Tier

**File:** `messenger.py` · reply block · helper `_sort_choose_results` (D4)

`_detect_target_category(db, page.id, text)` scopes the cascade when exactly one category matches.

**`tier="choose"` (D4 ordering):** `_sort_choose_results(db, page.id, results, limit=5)`:
- Reads `top_selling_cache.get(page.id)` (Redis, 1h). Miss → `product_repo.top_selling_for_page(db, page.id, limit=100)` and cache-write.
- If any candidate has confirmed sales (`sold_count > 0`), returns them sorted by (top-selling rank asc, price asc) with `used_top_selling=True`.
- Otherwise sorted by price asc.
- Header: "🔥 বেশি বিক্রি হচ্ছে এই ৫টি:" vs "সাশ্রয়ী দামে:" (or budget label).
- Appends `_CHOOSE_HINT` and saves `_display` to `last_search_results`.

**`tier="found"`:** single product card via `_build_product_reply`. `_WISHLIST_HINT` appended.

**`tier="similar"`:** product card with header "এটা কি খুঁজছেন? 🔍" + `_WISHLIST_HINT`.

**`tier="none"`:** four sub-paths — budget-only, named-product-but-outside-budget, target-category-with-alternatives, or catalog-summary fallback.

---

## Section 28 — Message Delivery

**File:** `messenger.py` · `send_text_message(sender_psid, message_text, page_id, access_token)`

Single outbound function. Messages > `_MSG_CHAR_LIMIT = 1900` chars are split by `_split_message` (newline-first, then hard-cut). One HTTP POST per chunk to `https://graph.facebook.com/v25.0/{page_id}/messages` with `access_token` as query param.

Per successful send:
1. `convo_log.record_outbound(chunk, kind="text")`.
2. `_log_outbound_if_enabled(page_id, recipient_psid, chunk)`.
3. `_decrement_message_count(page_id)` — decrements `messages_remaining` on `PageAccount`. Balance-zero triggers `active → halted` and disables `page.llm_enabled`.

---

## Full Flow Summary

```
Facebook Webhook
 │
 ├─ Section 1:  Extract sender_psid, skip echo
 ├─ Section 2:  Page lookup + convo_log.start_event
 ├─ Section 3:  LLM gate (Redis-cached subscription snapshot;
 │              inline active→grace + inline grace→hard-delete)
 ├─ Section 4:  URL-first direct product resolver
 ├─ Section 5:  Attachment redirect (Bangla-only)
 │
 │  [text message path]
 ├─ Section 6:  Order form parser (11-digit phone validation,
 │              empty-cart guard, idempotency, order create + cache invalidate)
 ├─ Section 7:  Query rewriter (always on) + recent_turns append
 ├─ Section 8:  Session follow-up resolver (cheap/expensive/ordinal/reference)
 ├─ Section 9:  "Add Wishlist" command
 ├─ Section 10: "Place Order" command (strict empty-cart)
 ├─ Section 11: Budget follow-up (top-selling ordering when applicable)
 ├─ Section 12: Unified 11-digit lookup (code + phone, Redis cache)
 ├─ Section 13: Wishlist qty update / add (ProductName (N))
 ├─ Section 14: Pure-digit guard (neutral not-found reply)
 ├─ Section 15: Direct exact-name product resolver
 │
 ├─ Section 16: Intent classification
 │    Stage -1: Seed table (pg_trgm 0.35)
 │    Stage 1:  Collapsed cache lookup — exact / embedding / unrecognized
 │    Stage 2:  LLM gpt-4o (order_intent demoted to product_search post-hoc)
 │
 ├─ Section 17: Intent → handler routing
 │    business_info → second LLM call (gpt-4o-mini)
 │    checkout_intent → payment form (same as Place Order)
 │    order_status_inquiry → asks for 11-digit token
 │
 │  [product_search path]
 ├─ Section 18: Wishlist-first check (fuzzy match against cart via Redis mirror)
 ├─ Section 19: Search cache check + query expansion
 ├─ Section 20: Layer 1 — Exact match
 ├─ Section 21: Layer 1.5 — Keyword contains + score ≥ 0.34
 ├─ Section 22: Layer 2 — Fuzzy (pg_trgm 0.35)
 ├─ Section 23: Layer 2.5 — Fulltext + keyword gate
 ├─ Section 24: Layer 2.7 — Type synonyms (short queries)
 ├─ Section 25: Layer 3 — Adaptive multi-vector + type gate
 ├─ Section 26: Tier resolution (found / choose / similar / none)
 ├─ Section 27: Reply building (choose-tier top-selling ordering)
 └─ Section 28: Message delivery (Graph API v25.0, split at 1900 chars)
```
