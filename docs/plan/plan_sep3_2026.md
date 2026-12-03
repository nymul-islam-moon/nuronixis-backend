# Plan — Sep 3, 2026 · Search Flow Simplification and Cleanup

Analysis pass on `docs/architecture/search_flow.md` + live codebase.
Goal: remove dead/unnecessary complexity, collapse related sections into single powerful sections, and add targeted caching so the hot path avoids Postgres wherever it safely can.

Reference for locations: `messenger.py` = `app/modules/bot/services/messenger.py`, `intent.py` = `app/modules/bot/services/intent.py`, `cascade.py` = `app/modules/catalog/services/search/cascade.py`.

---

## Part A — Remove (dead code, useless features, wrong shape)

### A1. Kill language switching end-to-end
Product decision: input is EN or BN, output is always BN. No preferred-language state exists.

- `intent.py:82-115` — remove all 8 `switch_to_english` tuples from `STATIC_SEED_PHRASES`.
- `intent.py:66-68` — drop `switch_to_english` from `VALID_INTENTS` and its LLM prompt entry.
- `intent.py:435-463` — delete the `preferred_language` stub, `get_preferred_language()`, and any `preferred_language` field on session return.
- `messenger.py:1332-1352` — delete `switch_to_english` handler branch.
- `messenger.py` Section 5 (lines 704-713) — attachment redirect: drop the language lookup + EN/BN branching, always send `ATTACHMENT_REDIRECT_REPLY_BN`. Delete `ATTACHMENT_REDIRECT_REPLY_EN` constant.
- Anywhere else `lang` is read: replace with hard-coded `"bn"` and then delete the parameter.
- Seed table row cleanup in DB (drop the switch_to_english seeds); next boot reseeds only what remains.

Search flow doc: strike references to language selection in Sections 5, 15, 20.

### A2. Remove hybrid search entirely
Never enabled in prod, adds a whole parallel path that duplicates the cascade.

- `app/core/settings.py:71` — delete `SEARCH_HYBRID_ENABLED`.
- `cascade.py:305-316` — delete the `if settings.SEARCH_HYBRID_ENABLED:` short-circuit.
- Delete `app/modules/catalog/services/search/hybrid_search.py`.
- Delete the import at the top of `cascade.py`.

Search flow doc: delete Section 22a and the summary bullet.

### A3. Remove `off_topic` intent
No product use case; the polite redirect adds LLM cost for no gain.

- `intent.py:66-68, 144-145` — drop `off_topic` from `VALID_INTENTS` and prompt.
- `messenger.py:1364-1365` — delete the `off_topic` handler branch. Anything the LLM would previously have called `off_topic` will fall to `unrecognized` (which already shows the catalog summary with a "didn't understand" header — that IS the right redirect).

### A4. Delete the `QUERY_REWRITER_ENABLED` config surface
User feedback: config flag is confusing and the feature "should just work or be gone." Decision: keep the rewriter (it materially improves pronoun follow-ups like "এটার ছোট সাইজ আছে?") but remove the boolean and always run it when there are ≥1 prior turns.

- `app/core/settings.py:73` — delete `QUERY_REWRITER_ENABLED`.
- `messenger.py:~1287-1295` — remove the `if settings.QUERY_REWRITER_ENABLED:` wrapper; call the rewriter unconditionally when `session_row.recent_turns` is non-empty. Skip on first message (nothing to resolve against).
- Doc: rewrite Section 7 to remove the flag; describe as "runs when prior context exists."

### A5. Retire the weekly subscription lifecycle scheduler
Since Section 3 (LLM gate) already transitions `active → grace` inline on expiry, the scheduler's only remaining job is the grace-window hard-delete pass. Fold that into the same inline path: when the gate loads a page whose grace window is fully expired, run the delete there and return the standard "subscription_inactive" reply. Then delete:

- `app/modules/billing/services/schedulers.py` — remove `_subscription_lifecycle_loop()` and the APScheduler wiring for it.
- `app/main.py` — remove the scheduler start call for this loop.
- Keep the `subscription_lifecycle_service` function; call it from the inline gate.

Verify no other job depends on it.

### A6. Prune hard-coded greeting seeds (audit, not blanket delete)
User questions whether "hi / hello" seeds are still needed given the LLM sees the last 3 turns.

- Keep the seed table (Stage -1 is genuinely cheaper than an LLM call for pure greetings and identity probes).
- Audit `STATIC_SEED_PHRASES` at `intent.py:82-115` and cut anything that isn't a bare greeting or identity probe. Drop the switch_to_english block (A1 already covers this).
- Threshold and mechanism stay as-is.

---

## Part B — Collapse (multiple sections that should be one)

### B1. Merge "URL match" (Section 4) and "single-product intent" into one **direct product resolver**
Today, a user pasting a product name and a user pasting a link are handled by totally different code paths. Unify:

- New helper `resolve_direct_product(db, page_id, text)` that:
  1. Extracts URLs; if any match a page product via `product_repo.find_by_post_link_for_page`, return that product.
  2. Otherwise, if the trimmed text is one line and matches a product name at ≥0.9 fuzzy ratio, return that product.
- If it returns a product, run the shared "cart check + product card + set_last_search_results" tail (same body as current Section 4).
- One source of truth for "user told us exactly which product they mean."

### B2. Collapse Section 9 ("Add Wishlist") + Section 10 ("Place Order") + Section 13 (`ProductName (N)`) into one **wishlist command router**
All three are wishlist-mutation commands. Move them behind one entry point that parses the intent (add / update-qty / place-order) and dispatches. Same file, same section in the doc — but one function, one place to reason about empty-cart handling.

Empty-cart rule (user-stated, enforce here):
- `Place Order` when cart empty AND no `last_search_results` → "উইশলিস্টে কোনো পণ্য নেই" (already the behavior at `messenger.py:965-978`; keep it).
- `Place Order` when cart empty BUT `last_search_results` has exactly 1 item — CURRENTLY falls through and uses the last-shown product. **Change:** require an explicit wishlist add first. Cleaner mental model.

### B3. Collapse intent cascade Stages 0, 1, 1.5 into one **`intent_cache_lookup`** call
Sections 16, 17, 18 all read from cache tables and return the same shape. Wrap them in one repo function that:
1. Exact `query_text` match on `intent_cache`.
2. If single-word: exact match on `unrecognized_queries`.
3. Embedding cosine on `intent_cache` (skip if table empty).

Search flow doc: sections become one "Stage 1 — Cache lookup" with three lettered sub-checks.

---

## Part C — Add (targeted caches for zero-DB hot paths)

Rule of thumb: use Redis (already in the stack via `subscription_cache`) with a small TTL, invalidate on write.

### C1. Unified 11-digit lookup — order code + phone (single path, single cache)
Product decision: order codes are fixed at 11 digits, BD phone numbers are 11 digits. We do NOT try to guess which one the user meant — when an 11-digit token arrives we check BOTH in parallel and answer with whichever hits.

- Drop the Luhn distinction on the input side. Any `\b\d{11}\b` token in the message triggers the lookup.
- New `orders_repo.find_by_code_or_phone(db, page_id, psid, token)` — single SQL that ORs `order_code = :t OR customer_phone = :t OR payer_phone = :t`, scoped to `psid` so users only see their own orders.
- Cache the result in Redis: key `order:lookup:{page_id}:{psid}:{token}` → JSON status summary. TTL 5 min.
- Invalidate on order status change (admin approves / rejects / delivered) and on order create for that psid.
- The gated reply for a not-found token should be neutral: "এই ১১-সংখ্যার নম্বরে কোনো অর্ডার পাইনি — অর্ডার আইডি বা ফোন নম্বর ঠিক আছে কি?" (doesn't reveal whether the token was well-formed as an order code).
- File: new `app/integrations/order_lookup_cache.py`; call site replaces `messenger.py:1141-1154` (Section 12) AND absorbs Section 14 (pure-digit guard becomes: 11 digits → this lookup, other lengths → the existing "send your 11-digit order ID or phone" reply).
- `order_code_util.is_valid_format` (Luhn) is still used at code GENERATION time so we don't mint colliding codes; it's just no longer a gate on input.

### C2. Wishlist cache — pending-to-order cart mirror
Cart is stored in `session_context["cart"]` on the session row. Every wishlist read/mutation currently loads the session row. Mirror the pending cart (products added but not yet ordered) in Redis so wishlist reads and the C6 pre-search check are zero-DB.

- Key: `wishlist:pending:{page_id}:{psid}` → cart JSON. TTL matches the session inactivity window (confirmed in answer to Q1).
- Write-through on every `_save_cart` / `_clear_cart`.
- On successful order create (`Section 6 — Order Form Parser`), clear the key — the cart is no longer pending, it became an order.
- No "last order" cache. Any order-history question funnels through C1 (user gives 11 digits — code or phone — and we answer). This deliberately removes the `order_status_inquiry` shortcut path from the LLM router; the LLM should instead reply "please send your 11-digit order ID or phone number" and let C1 do the work.

### C3. Top-selling — `sold_count` column + Redis cache
Product decision (from Q2): do NOT compute from `OrderItem` joins over a rolling window. Instead, add a persistent `sold_count` integer column on `products`, incremented atomically when an order is APPROVED from the page admin panel.

- Schema change → **full DB reset** (drop `products` + all FKs with CASCADE, recreate via `create_all`, reseed). Per project rules: no `ALTER TABLE`, no Alembic. Coordinate with user before running the reset.
- New column: `products.sold_count INTEGER NOT NULL DEFAULT 0`.
- Increment hook: in the page-admin "approve order" service (find in `app/modules/customers/services/`), after status → APPROVED, run `UPDATE products SET sold_count = sold_count + :qty WHERE id = :product_id` for each `OrderItem`. Same transaction as the status change.
- New `product_repo.top_selling_for_page(db, page_id, limit=100, category=None)` — trivial `ORDER BY sold_count DESC, price ASC LIMIT 100`.
- Redis key: `top_selling:{page_id}` → array of product IDs. TTL 1 hour. Invalidated by the same approve-order hook (refresh on next read).
- Use in Section 29 `tier="choose"` sorting: intersect the choose-set with the cached top-100; matches go first, then remaining by price asc. New pages with all-zero `sold_count` naturally fall to price-asc order (which is what we want).
- Use for the "top 5 in this category" reply when a page has many products of a type (100 oils case).

### C4. Wishlist-first check inside product_search
User story: customer already added product X, didn't order, comes back and asks for X. Before hitting the cascade, check Redis wishlist (C2):

- At the top of the `product_search` branch (before Section 21), fuzzy-match `text_for_search` against cart item names (threshold ≥ 0.75).
- On hit: reply "✅ Fish - Rui already in your wishlist — reply 'Place Order' to check out, or send `Fish - Rui (0)` to remove."
- Zero DB, zero LLM.

### C5. LLM-active + subscription snapshot: already cached (Section 3 uses Redis)
No new work. Just confirm invalidation on: admin toggles `llm_enabled`, bundle assignment, state transition. Add a quick unit test for each invalidation trigger.

---

## Part D — Fix (correctness bugs called out by user)

### D1. "i want to buy Fish - Rui (1.5kg/L)" incorrectly adds to wishlist
Reproduce first, then fix. Hypothesis: LLM returns `order_intent` (natural — "i want to buy" IS a purchase signal), routing sends it to `_cart_add_product` in the Section 20 `order_intent` branch. That's actually the DESIGNED behavior per Section 20's routing table.

User's expectation: wishlist add should ONLY happen on the exact phrase "Add Wishlist". The LLM `order_intent` path should behave like `product_search` — show the card with "Add Wishlist" and "Place Order" hints — NOT silently add to cart.

Fix: `messenger.py:~1470` (`order_intent` handler) — replace `_cart_add_product(...)` with the same product-card reply used by tier="found". Remove the auto-add. Wishlist mutation is only ever the explicit "Add Wishlist" phrase or `ProductName (N)` syntax.

### D2. Order form phone validation
`orders.try_parse_order_form` (`app/modules/customers/services/orders.py:38-58`) accepts any phone shape.

Fix: after field parse, validate `phone` and `payer_phone` are exactly 11 digits (`^\d{11}$`). If either fails, reply listing which field is malformed with the corrected example format. Do this at parse time so we don't wait until order-create to complain.

### D3. `_PLACE_ORDER_RE` when wishlist empty
Currently the "no products" branch (`messenger.py:965-978`) falls back to `last_search_results[0]` if cart is empty. Per user: if wishlist is empty, Place Order must not work. Tighten:

- Empty cart → always reply "উইশলিস্টে কোনো পণ্য নেই — প্রথমে পণ্য যোগ করুন" and return. Do NOT fall back to `last_search_results`.

### D4. Multi-product "choose" ordering when page has many variants (100 oils)
Per user: when a page uploads 100 oils and customer asks for oil, show either top-5 selling OR top-5 cheapest.

Fix in `cascade.py` `_resolve_tier` (lines 150-162) and `messenger.py` reply builder (Section 29 `tier="choose"` at lines ~1545-1741):
- If `top_selling_for_page` (C3) has any overlap → sort by (`sold_count` desc, then price asc). Take 5.
- Else → sort by price asc. Take 5. (current behavior)
- Reply header adapts: "🔥 বেশি বিক্রি হচ্ছে এই ৫টি:" vs "সাশ্রয়ী দামে ৫টি:".

---

## Part E — Search flow doc rewrite (after A/B/C/D land)

Rewrite `docs/architecture/search_flow.md` around the collapsed sections. Target: fewer, more powerful sections that map 1:1 to real functions.

New structure:
1. Webhook entry
2. Page lookup
3. Gate check (LLM active + subscription, both cached, inline grace transition)
4. Direct product resolver (URL or exact name — was Sections 4 + parts of 22)
5. Attachment redirect (Bangla-only, was Section 5)
6. Order form parser (was Section 6)
7. Query rewriter (unconditional, was Section 7)
8. Session follow-up (was Section 8)
9. Wishlist command router (was Sections 9 + 10 + 13)
10. Unified 11-digit lookup with cache — checks order_code + customer_phone + payer_phone in parallel (was Sections 12 + 14, replaced by C1)
11. Budget follow-up (was Section 11)
12. Intent classification: (a) seed table, (b) cache lookup [collapsed 0/1/1.5], (c) LLM
13. Intent → handler routing (with fixed `order_intent` per D1)
14. Wishlist-first check for product_search (new, C4)
15. Search cascade: Layer 1 exact → 1.5 keyword → 2 fuzzy → 2.5 fulltext → 2.7 type synonyms → 3 multi-vector
16. Tier resolution (with top-selling ordering, D4)
17. Reply building
18. Message delivery

---

## Part F — Execution order (git-flow, one feature branch per part)

Per project rules: feature branch off `develop`, `--no-ff` merge, one-line commit messages, no Claude co-author, DB schema changes = full reset (no ALTER TABLE), Clean Architecture + Repository Pattern for anything new, `ApiResponse` wrapper for any endpoint touched, ask before any doc file, never touch Docker.

Suggested order (each is a separate feature branch, small mini-commits inside):

1. **`feature/cleanup-language-switching`** — Part A1 only. Low risk, no schema change.
2. **`feature/remove-hybrid-search`** — Part A2. Delete-only.
3. **`feature/remove-off-topic`** — Part A3.
4. **`feature/query-rewriter-always-on`** — Part A4.
5. **`feature/retire-subscription-scheduler`** — Part A5. Verify inline delete-on-expired-grace path first.
6. **`feature/seed-phrase-audit`** — Part A6.
7. **`feature/order-intent-behavior-fix`** — Part D1. Highest user-facing correctness win.
8. **`feature/order-form-phone-validation`** — Part D2.
9. **`feature/place-order-strict-empty-cart`** — Part D3.
10. **`feature/unified-11digit-lookup`** — Part C1. Merges order-code + phone lookup + cache into one path; removes `order_status_inquiry` LLM shortcut.
11. **`feature/wishlist-pending-cache`** — Part C2.
12. **`feature/sold-count-and-top-selling`** — Part C3. **DB reset required** (add `products.sold_count`). Coordinate with user before running the reset. Includes approve-order hook + Redis cache.
13. **`feature/wishlist-first-search`** — Part C4. Requires C2.
14. **`feature/choose-tier-top-selling`** — Part D4. Requires C3.
15. **`feature/collapse-wishlist-commands`** — Part B2.
16. **`feature/direct-product-resolver`** — Part B1.
17. **`feature/intent-cache-collapse`** — Part B3.
18. **`feature/rewrite-search-flow-doc`** — Part E (docs only, ask before creating anything new).

Each merge → tick the corresponding checkbox in `VersionOne.md` / `VersionTwo.md` in the same session.

---

## Resolved decisions (from user, 2026-09-03)

1. **Wishlist cache TTL** — matches session inactivity window (not a fixed 30 min).
2. **Top-selling source** — persistent `products.sold_count` column, incremented +1 per unit on order approval. No rolling window. Cache top 100 by `sold_count DESC`.
3. **Phone lookup scope** — psid-scoped (privacy).
4. **Seed table** — keep for greetings + identity probes only; switch_to_english entries removed (A1).
5. **Direct product resolver fuzzy threshold** — 0.9 approved as starting point; tune later if the resolver over/under-fires.
6. **`order_status_inquiry` LLM intent** — removed. Any status question funnels through C1 (user sends 11-digit code OR phone).
