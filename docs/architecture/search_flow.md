# CueBee — Message-to-Response Flow

Every user message passes through a fixed sequence of gates before a reply is sent.
Each section below covers exactly one step.

---

## Section 1 — Webhook Entry Point

**File:** `app/modules/bot/services/messenger.py` · `process_messaging_event(event, page_id)`

Facebook POSTs a JSON payload to `/webhook`. The router extracts the event and calls
`process_messaging_event`. The first two things checked:

1. `sender_psid` must be present in `event["sender"]["id"]` — if missing, drop silently.
2. `message.get("is_echo")` must be False — Facebook echoes the bot's own outbound
   messages back through the webhook; these are skipped immediately.

A `SessionLocal()` database connection is opened and stays open for the entire request
(closed in `finally` at line 1763).

**Example**
```
Incoming: {"sender": {"id": "27289540357383236"}, "message": {"text": "do you have fish?"}}
Extracted: sender_psid = "27289540357383236", text = "do you have fish?", is_echo = False → continue
```

---

## Section 2 — Page Lookup

**File:** `messenger.py` · lines 593–598

`page_service.get_page_by_meta_id(db, page_id)` looks up the Page row by the Meta
page ID that Facebook sent in the webhook URL path. If no row exists, the message is
logged as "Unregistered page_id" and dropped. On success, `page.meta_page_access_token`
is extracted — every outbound Messenger call uses it. `convo_log.start_event(...)` is
called immediately after (lines 600–606) to open the inbound log entry before any
further processing.

**Example**
```
page_id from URL = "1169867076216314"
→ DB: SELECT * FROM pages WHERE meta_page_id = '1169867076216314'
→ Found: page.id = <uuid>, access_token = "EAA..."
→ convo_log.start_event(page_id=..., psid=..., inbound_text=...)
→ Continue
```

---

## Section 3 — LLM Gate Check

**File:** `messenger.py` · `_llm_gate_check(db, page)` · lines 200–240

Before any processing, the bot checks two conditions:

1. `llm_activation_service.is_llm_active(db, page.id)` — admin can hard-disable the
   bot per page. If False → reason `"llm_disabled"`.
2. `subscription_cache.get_snapshot(page.id)` — reads a **Redis-cached snapshot** of
   the `PageAccount` row (skips Postgres on the hot path). Four possible reasons:
   - `None` snapshot → `"subscription_inactive"` (no BundlePack ever assigned)
   - state `"halted"` → `"subscription_halted"`
   - state `"grace"` → `"subscription_grace"`
   - state `"inactive"` → `"subscription_inactive"`

**Real-time expiry check:** if `server_paid_until` has passed, the gate transitions
the `PageAccount` row to `GRACE` inline (sets `acc.subscription_state`,
`acc.grace_started_at`, sets `page.llm_enabled = False`, commits, invalidates the
Redis cache) — no scheduler dependency.

On block: calls `_gated_reply_for(db, page, gate_reason)` which returns a **different
message per reason**: `halt_message_bangla` from GlobalConfig for halted, a grace
message with days-remaining for grace/inactive, and the generic `GATED_REPLY_BN` only
for `llm_disabled`. Sends that reply and returns. Nothing else runs.

After the gate passes: logs the per-message anchor cost via `log_cost(db, page_id=...,
operation="webhook_message", cost_bdt=ANCHOR_PER_MESSAGE_BDT, ...)` (lines 619–628).

**Example**
```
Subscription state = "active", expiry in future → gate_ok = True → continue
Subscription state = "grace"  → gate_ok = False → reply = global_config.grace_message_bangla(db, days_left) → return
llm_enabled = False           → gate_ok = False → reason = "llm_disabled" → reply = GATED_REPLY_BN → return
```

---

## Section 4 — URL-First Short-Circuit

**File:** `messenger.py` · `_collect_urls(message)` · lines 639–698

`_collect_urls` scans both the message text and any link-preview attachments for
`http(s)://` URLs using `_URL_RE`. For each URL found,
`product_repo.find_by_post_link_for_page(db, page.id, url)` queries the DB.

- **Match found:**
  - Serialize the product, call `intent.set_last_search_results`.
  - **Cart check:** load the session and check if the product is already in
    `session_context["cart"]`. If yes — show current wishlist state (qty, update/remove
    hints) instead of the product card. If no — show the standard product card with
    price, stock, and post link.
  - `return` — never falls through to attachment detection or intent classification.
- **No match for any URL:** reply
  "দুঃখিত, এই লিংকের পণ্যটি আমাদের ক্যাটালগে খুঁজে পাচ্ছি না..." (optionally appended
  with the page's Facebook URL) and `return`.

This runs **before** attachment detection so Facebook's link-preview attachment
(which wraps a shared post URL) is handled correctly.

**Example**
```
User sends: "https://grocerystore.example/products/fish-rui-1-5kg-l-283"
→ find_by_post_link_for_page → found: Fish - Rui (1.5kg/L)
→ cart check: product not in cart
→ set last_search_results = [Fish - Rui (1.5kg/L)]
→ reply with product card → return
```

---

## Section 5 — Attachment Redirect

**File:** `messenger.py` · lines 704–713

If `message.get("attachments")` is truthy (and no URL triggered a `return` in Section 4),
the bot:

1. Calls `intent.get_preferred_language(db, sender_psid, page.id)` for a language lookup.
2. Selects `ATTACHMENT_REDIRECT_REPLY_BN` or `ATTACHMENT_REDIRECT_REPLY_EN` based on
   the preferred language.
3. Iterates `message["attachments"]` and **sends the redirect reply once per attachment**
   (multiple attachments → multiple sends).
4. `return` — no intent classification happens.

**Example**
```
User sends a photo → message["attachments"] exists, no URL matched in Section 4
→ language lookup → Bangla
→ loop: 1 attachment → send ATTACHMENT_REDIRECT_REPLY_BN → return
```

---

## Section 6 — Order Form Parser (S8.M10)

**File:** `messenger.py` · lines 721–873
**Service:** `orders.try_parse_order_form(text)`

Runs **before** any intent classification. `try_parse_order_form` checks whether the
text contains order form field markers (`Name:`, `Phone:`, `Address:`, `Payer Phone:`,
`Transaction ID:`). The form-signal gate then requires at least one of
`transaction_id`, `payer_phone`, or `address` to be non-empty — a message that only
has `Name:` and `Phone:` does **not** trigger this path.

**Partial form (required fields missing):**
Replies with the blank form template listing the missing field names by label (e.g.
"Address, Transaction ID") and `return`.

**Complete form:**
1. **Idempotency pre-check:** `orders.find_by_txn(db, page.id, psid, txn)` — if the
   same transaction ID already exists, reply "already received" without touching the DB.
2. **Delivery zone and charge:** `orders.determine_delivery_zone` + per-area override
   lookup from `biz["delivery_area_overrides"]`.
3. **Resolve what was ordered:** prefer the accumulated cart
   (`session_context["cart"]`), fall back to `last_search_results[0]` for legacy
   single-product sessions.
4. `db.add(Order(...))` + `db.flush()` → `db.add(OrderItem(...))` for each cart item.
5. `db.commit()` — on `IntegrityError` (race condition on the unique
   `(page, psid, txn)` constraint) → rollback, reply "already received".
6. On success: `_clear_cart(db, session_row)`, reply with the order code + 24-hour
   confirmation message.

**Example**
```
User sends:
  Name: Nymul Islam Moon
  Phone: 1339315497
  Address: Mirpur Dhaka
  Payer Phone: 1339315497
  Transaction ID: dwefwertr

→ try_parse_order_form → _has_form_signal = True (address present)
→ all REQUIRED_FORM_FIELDS present → no missing fields
→ find_by_txn("dwefwertr") → None (new)
→ delivery zone calc → charge = 150
→ cart = [Fish - Rui (1.5kg/L) qty=5, Sugar - Low-Calorie (3kg/L) qty=15]
→ Order created, order_code = "88049183119"
→ _clear_cart → reply "📦 অর্ডার আইডি: 88049183119 ... ২৪ ঘন্টার মধ্যে নিশ্চিত..."
```

---

## Section 7 — Query Rewriter (B1)

**File:** `messenger.py` · lines 881–904
**Service:** `query_rewriter.rewrite_query(db, page.id, session_row, text)`

Only runs when `QUERY_REWRITER_ENABLED=True`. Resolves pronoun-heavy or
context-dependent follow-ups into standalone English search queries before
any further processing. Sets `text_for_search` (used by everything downstream).
If rewriting fires, logs `[QUERY_REWRITER] raw=... rewritten=...`.

**Separately** (always runs when `session_row is not None`, regardless of whether the
rewriter fired): appends the current inbound turn to `session_row.recent_turns` (capped
to last 3 entries, lines 897–904). This is passed to the LLM at Stage 2 for
conversation context.

**Example**
```
User just saw "Fish - Rui (1.5kg/L)". Sends: "এটার ছোট সাইজ আছে?"
→ rewriter sees recent_turns → rewrites to "Fish Rui small size"
→ text_for_search = "Fish Rui small size"
→ (always) append {"role": "user", "text": "এটার ছোট সাইজ আছে?"} to session_row.recent_turns
```

---

## Section 8 — Session Follow-Up Resolution

**File:** `messenger.py` · line 908
**Function:** `intent.try_resolve_followup(db, sender_psid, page.id, text_for_search)`

Runs **before** intent classification. Checks `session_row.last_search_results` (the
products most recently shown to this user) and resolves cheap/expensive/ordinal/reference
follow-ups **without** calling the LLM:

| Trigger words | Action |
|---|---|
| "cheap", "cheapest", "সস্তা", "budget" | Sort `last_search_results` ascending by effective price, return index 0 |
| "expensive", "costly", "দামি", "premium" | Sort descending, return index 0 |
| "first one", "প্রথমটা" | Return `last_search_results[0]` |
| "second one", "দ্বিতীয়টা" | Return `last_search_results[1]` |
| "last one", "শেষটা" | Return `last_search_results[-1]` |
| "this one", "এটা", "ওটা" | Return `last_search_results[0]` (only if exactly 1 item) |

Returns `None` if `last_search_results` is empty or no keyword matched — caller
falls through to Section 9.

On match: builds a product card reply and returns. `last_search_results` is **not**
overwritten so a follow-up "expensive" after "cheap" still resolves against the full
original list.

**Example**
```
User saw: [Fish-Katla ৳141, Fish-Pangas ৳148, Fish-Rui ৳305]  (last_search_results)
User sends: "cheap one"
→ try_resolve_followup → FOLLOWUP_CHEAP_WORDS matched
→ sort by price → Fish-Katla (500g/ml) ৳141
→ reply with product card → return (no LLM call)
```

---

## Section 9 — "Add Wishlist" Command

**File:** `messenger.py` · lines 923–963
**Regex:** `_WISHLIST_ADD_RE = r"\badd\s+wishlist\b"` (case-insensitive)

Intercepts the exact phrase "Add Wishlist" before intent classification. Three branches:

1. `last_search_results` is **empty** → reply "প্রথমে পণ্য খুঁজুন..." → `return`.
2. **More than one** product in `last_search_results` → reply asking user to type the
   specific product name + size first (multi-item selection guard).
3. **Exactly one** product → call `_cart_add_product(db, session_row, product)`:
   - If product already in cart (`id` match) → reply showing current qty + instructions
     to change it via `ProductName (N)` syntax (no duplicate added).
   - If new → append to `session_context["cart"]`, `_save_cart` (with `flag_modified`),
     reply with updated wishlist summary.

**Example**
```
User searched "Fish - Rui (1.5kg/L)" → last_search_results = [Fish-Rui-1.5kg]
User sends: "Add Wishlist"
→ len(last_search_results) == 1 → _cart_add_product
→ product not in cart → cart: [Fish-Rui-1.5kg qty=1]
→ reply "✅ Fish - Rui (1.5kg/L) (৳421) উইশলিস্টে যোগ হয়েছে!"
```

```
User saw 5 Fish Rui variants (tier=choose) → last_search_results = 5 items
User sends: "Add Wishlist"
→ len(last_search_results) == 5 → reply "একাধিক পণ্য দেখানো হয়েছে, সঠিক নাম লিখুন"
```

---

## Section 10 — "Place Order" Command

**File:** `messenger.py` · lines 965–1062
**Regex:** `_PLACE_ORDER_RE = r"\bplace\s+order\b"` (case-insensitive)

Intercepts "Place Order" before intent classification. Reads `_po_cart = _get_cart(_po_row)`.

- If cart is empty **and** no `last_search_results` → "উইশলিস্টে কোনো পণ্য নেই" → `return`.
- **Pending-order reminder:** checks `orders_repo.find_recent_by_psid` — if the most
  recent order is `AWAITING_ADMIN_REVIEW`, prepends a warning block to the reply.
- **No payment methods configured:** sends a "not ready to take orders" reply and `return`.
- If payment methods exist → build the payment form:
  - Wishlist summary (cart items with subtotals, or last shown single product).
  - **COD branching:** if `cod_enabled=True` → only delivery charge is due upfront,
    product total paid on delivery; if `cod_enabled=False` → full amount (product +
    delivery) due upfront.
  - **Area override listing:** if `delivery_area_overrides` is non-empty, lists each
    area and its charge under a `📍` header.
  - Payment method numbers.
  - The blank form template (`Name: / Phone: / Address: / Payer Phone: / Transaction ID:`).

**Example**
```
Cart: [Fish-Rui-1.5kg qty=5, Sugar-Low-Calorie qty=15], cod_enabled=False
User sends: "Place Order"
→ pending-order reminder: none
→ summary:
  পণ্য: Fish - Rui (1.5kg/L) — ৳421 × 5 = ৳2105
  পণ্য: Sugar - Low-Calorie (3kg/L) — ৳331 × 15 = ৳4965
  💵 আগাম পরিশোধযোগ্য মোট: ৳7220 (পণ্য ৳7070 + ডেলিভারি ৳150)
→ reply with form template
```

---

## Section 11 — Budget Follow-Up

**File:** `messenger.py` · lines 1064–1139

After the "Place Order" check, `extract_price_constraints(text)` extracts
`min_price` / `max_price`. The guard `_is_pure_price_message` fires only when the
message has price tokens **and** no non-noise product words (after stripping a
`_PRICE_NOISE` set of filler words like "budget", "under", "taka"). Messages like
"tea between 400 to 500" contain product words and fall through to normal intent
classification.

When `_is_pure_price_message` is True and `last_search_results` is non-empty:
- Derives a re-search query by joining the first 3 product names from `last_search_results`.
- Calls `search.search_products(...)` with those price constraints.
- **Tier sub-branches:**
  - `"choose"` → sort by price, show top 5 with `_WL_CHOOSE_HINT`.
  - `"found"` or `"similar"` → show product card with budget label header.
  - Anything else → "দুঃখিত, এই বাজেটে কোনো পণ্য পাওয়া যাচ্ছে না" → `return`.

If `last_search_results` is empty, the budget guard does not fire and the message falls
through to the order-code check.

**Example**
```
User just saw: [Fish-Rui variants]  (last_search_results)
User sends: "500 taka budget"   ← no product words after stripping noise
→ _is_pure_price_message = True, last_shown present
→ derived_query = "Fish - Rui (500g/ml) Fish - Rui (1kg/L) Fish - Rui (1.5kg/L)"
→ search_products(derived_query, max_price=500, limit=5)
→ tier="choose" → sort → Fish-Rui-500g ৳146, Fish-Rui-1kg ৳305 → reply
```

---

## Section 12 — Order Code Short-Circuit (11-digit)

**File:** `messenger.py` · lines 1141–1154
**Regex:** `_ORDER_CODE_RE = r"\b(\d{11})\b"`

`_ORDER_CODE_RE.findall(text)` collects **all** 11-digit tokens in the message.
For each candidate:
1. `order_code_util.is_valid_format(candidate)` — Luhn validation before touching the DB.
   If invalid, skip to next candidate.
2. `orders_repo.find_by_code_for_psid(db, page.id, sender_psid, code)` — scoped to
   this user so customers can only look up their own orders.
3. On match: `_format_order_status_reply(order)` builds a Bangla status summary, sends
   it, and `return`. If the code is Luhn-valid but not found in the DB, iteration
   continues to the next candidate.

No intent classification runs when a code is found.

**Example**
```
User sends: "88049183119"
→ _ORDER_CODE_RE.findall → ["88049183119"]
→ is_valid_format("88049183119") → True
→ find_by_code_for_psid → Order found, status="awaiting_admin_review"
→ reply "🧾 অর্ডার আইডি: 88049183119 ... স্ট্যাটাস: যাচাইয়ের অপেক্ষায়"
```

---

## Section 13 — Stage 0a: Wishlist Quantity Update / Add

**File:** `messenger.py` · lines 1156–1283
**Regex:** `_WISHLIST_QTY_RE = r"^(.+?)\s*\((\d+)\)\s*$"` (per line)

Handles the `ProductName (N)` format before the LLM. Iterates every line of the
message and collects matches.

For each match `(name, qty)`:
1. `_fuzzy_match_cart_item(cart, name, threshold=0.75)` — exact → substring → SequenceMatcher.
   - **Match in cart + qty > 0:** update `c["qty"] = qty`.
   - **Match in cart + qty == 0:** remove item from cart list.
   - **No cart match + qty > 0:** search catalog with `limit=6`. Filter results to those
     with `SequenceMatcher(name, product_name).ratio() >= 0.65`.
     - **Multiple close matches (> 1):** reply with sorted options list and ask user to
       specify with full name + size → `return`.
     - **Exactly 1 close match:** add to cart at qty N (or update if already present).
     - **0 close matches:** reply "পাওয়া যায়নি, সঠিক নামে খুঁজুন" → `return`.
   - **No cart match + qty == 0:** all matched lines fell into this case →
     "এই পণ্যটি আপনার উইশলিস্টে নেই।" → `return`.

On success: `_save_cart(db, session_row, cart)` (uses `flag_modified` to force
SQLAlchemy dirty-track on the JSONB column), reply with updated wishlist summary.
If the cart becomes **empty** after removals (all items were qty=0), a distinct
"পণ্যটি উইশলিস্ট থেকে সরানো হয়েছে" reply is sent.

**Example — update qty in cart**
```
Cart: [Fish-Rui-1.5kg qty=1]
User sends: "Fish - Rui (1.5kg/L) (5)"
→ _WISHLIST_QTY_RE matches: name="Fish - Rui (1.5kg/L)", qty=5
→ _fuzzy_match_cart_item → exact match "Fish - Rui (1.5kg/L)"
→ c["qty"] = 5 → _save_cart
→ reply "✅ উইশলিস্ট আপডেট হয়েছে!"
```

**Example — remove from cart (qty=0)**
```
Cart: [Fish-Rui-1.5kg qty=5]
User sends: "Fish - Rui (1.5kg/L) (0)"
→ _WISHLIST_QTY_RE matches: name="Fish - Rui (1.5kg/L)", qty=0
→ cart match found → remove item → cart becomes []
→ reply "✅ পণ্যটি উইশলিস্ট থেকে সরানো হয়েছে।"
```

**Example — add to cart (not in cart)**
```
Cart: [] (empty)
User sends: "Fish - Rui (1.5kg/L) (5)"
→ cart empty, no fuzzy match → _wq_adds = [("Fish - Rui (1.5kg/L)", 5)]
→ search_products("Fish - Rui (1.5kg/L)", limit=6) → 1 close match (ratio=1.0)
→ append to cart → _save_cart
→ reply "✅ উইশলিস্ট আপডেট হয়েছে!"
```

---

## Section 14 — Stage 0b: Pure Digit Guard

**File:** `messenger.py` · lines 1285–1297
**Regex:** `r'^\s*\d+\s*$'`

A message that is **only** digits (no letters, no parens) is a phone number or a typo
— not a purchase signal. This prevents `order_intent` from treating a 10-digit phone
number as a quantity and adding the last-shown product to the wishlist.

Reply: "অর্ডার ট্র্যাক করতে আপনার ১১-সংখ্যার অর্ডার আইডি পাঠান। পণ্য খুঁজতে পণ্যের নাম লিখুন।"

Note: this fires **after** the 11-digit order code check (Section 12), so a valid order
code never hits this guard.

**Example**
```
User sends: "1339315497"   (10-digit phone number)
→ not matched by _ORDER_CODE_RE (10 digits, not 11)
→ matches r'^\s*\d+\s*$' → digit guard fires
→ reply "অর্ডার ট্র্যাক করতে..."  → return (no LLM call)
```

---

## Section 15 — Intent Classification: Stage -1 (Seed Table)

**File:** `app/modules/bot/services/intent.py` · line 246
**Function:** `seed_phrase_repo.find_best_fuzzy_match(db, normalized, threshold=0.35)`

The cheapest stage — a single pg_trgm similarity query against the `seed_phrases` table.
25 hardcoded phrases are seeded at startup: 10 greetings, 7 identity probes, and
**8 switch_to_english phrases**. `switch_to_english` is fully handled here and never
reaches the LLM. Threshold is 0.35 (not 0.75) because pg_trgm penalises single-character
edits on short strings heavily (`similarity("hi","hii") = 0.4`).

On match: returns `intent`, `cached_reply`, `source="seed_table"` — **no embedding
or LLM call**.

**Example**
```
User sends: "hii"
→ normalized = "hii"
→ seed_phrase fuzzy match: similarity("hii", "hi") = 0.4 ≥ 0.35 → match
→ return {intent: "greeting", cached_reply: "হ্যালো!", source: "seed_table"}
```

```
User sends: "speak in english"
→ seed_phrase fuzzy match → match
→ return {intent: "switch_to_english", cached_reply: "Sure! I'll continue in English from now.", source: "seed_table"}
```

---

## Section 16 — Intent Classification: Stage 0 (Exact Cache)

**File:** `intent.py` · line 258
**Function:** `intent_cache_repo.get_by_query_text(db, normalized)`

Exact string equality lookup on the `intent_cache` table. This table grows over time
as the LLM classifies new phrases (Stage 2 writes non-product intents here).
Increments `hit_count` and updates `last_used_at` on a hit. No embedding computed.

**Example**
```
User sends: "what are you selling?"
→ normalized = "what are you selling?"
→ SELECT from intent_cache WHERE query_text = 'what are you selling?'
→ Hit: {intent: "catalog_overview"} → return immediately
```

---

## Section 17 — Intent Classification: Stage 1 (Embedding Cache)

**File:** `intent.py` · lines 271–299
**Threshold:** `EMBEDDING_CACHE_THRESHOLD = 0.85`

`_embed(normalized)` calls `text-embedding-3-small` (1536-dim). The resulting vector
is compared against all rows in `intent_cache` via `find_closest_non_product` (sequential
cosine scan; if the table is empty, `candidate` is `None` and this stage is skipped).

If `similarity = 1 - distance >= 0.85` → cache hit. Returns stored intent + reply.

The intents **never** written to this cache are `product_search`, `order_intent`,
`checkout_intent`, and `complaint` — all are session-specific (cart state, products
shown, pending orders). The scan therefore only covers intents like `greeting`,
`off_topic`, `identity_probe`, `catalog_overview`.

On miss or similarity < 0.85 → fall through to Stage 1.5.

**Example**
```
User sends: "কেমন আছো" (not in seed table, not exact match)
→ embed("কেমন আছো") → vector [0.12, -0.34, ...]
→ nearest cache row: "কেমন আছেন" → similarity = 0.91 ≥ 0.85 → hit
→ return {intent: "greeting", source: "embedding_cache"}
```

---

## Section 18 — Intent Classification: Stage 1.5 (Unrecognized Cache)

**File:** `intent.py` · lines 301–315

Only fires for **single-word** inputs (`len(normalized.split()) == 1`).
Exact equality lookup on the `unrecognized_queries` table. This table stores words
the LLM previously classified as `unrecognized` (gibberish, typos with no catalog
meaning). Skipping the LLM for known garbage avoids repeated cost.

**Example**
```
User sends: "asdfgh"
→ single word → check unrecognized_queries WHERE query_text = 'asdfgh'
→ Hit (seen before) → return {intent: "unrecognized", source: "unrecognized_cache"}
```

---

## Section 19 — Intent Classification: Stage 2 (LLM — gpt-4o)

**File:** `intent.py` · lines 317–426

Only reached when Stages -1, 0, 1, 1.5 all missed.

**Single-word wrapping:** if the input is one word, it is wrapped as
`"do you have {word}?"` — only for the LLM; upstream stages saw the raw word. After
the LLM returns, if intent is `product_search` and input was single-word, the raw
word is restored as `normalized_query` (not the LLM's echo of the wrapped sentence).

**Context injection:** up to 3 recent turns from `session_row.recent_turns` are
prepended as `user`/`assistant` messages so the LLM understands conversational context.

**LLM call:** `gpt-4o`, temperature=0.2, `INTENT_SYSTEM_PROMPT` (defines valid
intents + output JSON schema).

**Output:** JSON with `intent`, `normalized_query`, `suggested_reply` (and `quantity`
when `order_intent`). Valid intents: `greeting`, `identity_probe`, `business_info`,
`catalog_overview`, `off_topic`, `product_search`, `order_intent`, `checkout_intent`,
`complaint`, `show_previous`, `order_status_inquiry`, `switch_to_english`, `unrecognized`.

**Error handling:**
- `CircuitOpenError` → returns `intent="system_backoff"` (no downstream processing).
- Any other exception → falls back to `intent="product_search"` with the raw text as
  the query (never raises to the caller).

**Caching:** non-product, non-order intents are written to `IntentCache` with their
embedding vector. `product_search`, `order_intent`, `checkout_intent`, and `complaint`
are **never cached** (all are session-specific). `unrecognized` is written to the
separate `UnrecognizedQuery` table (not `IntentCache`).

**LLM guard in messenger.py (line 1304):** after classification, if intent is
`order_intent` but the raw text contains no purchase-signal word (regex:
`nibo|kinbo|nebo|order|buy|add|confirm|take|book|purchase|নিব|কিনব|নেব|দাও|দিন|চাই|দে|নে`
or any digit `\d+`) → reclassify to `product_search`. Prevents bare product names
from being treated as buy signals.

**Example**
```
User sends: "do you have computer?"
→ Stage -1: no seed match
→ Stage 0: no exact cache
→ Stage 1: embedding similarity < 0.85
→ Stage 2: LLM → {"intent": "product_search", "normalized_query": "computer"}
→ LLM guard: no purchase signal → intent stays product_search
```

---

## Section 20 — Intent → Handler Routing

**File:** `messenger.py` · lines 1336–1543

After `classify_intent` returns, the intent string routes to a handler branch:

| Intent | What happens |
|---|---|
| `greeting` | New session: catalog summary + help menu. Repeat session: "হ্যাঁ বলুন, আর কিছু খুঁজছেন?" |
| `switch_to_english` | Returns seed-table cached reply (English confirmation) |
| `identity_probe` | Returns seed-table cached reply (bot-deflection) |
| `catalog_overview` | `_get_catalog_summary(db, page.id)` → lists categories/product count |
| `business_info` | `_answer_business_info_query(page, text, lang)` → **second LLM call** using `gpt-4o-mini` (temperature=0.3) with the page's `BusinessProfile` JSON as context |
| `off_topic` | Polite redirect to shopping |
| `complaint` | Sincere apology + offer to help |
| `order_status_inquiry` | `orders_repo.find_recent_by_psid` → show most recent order status |
| `show_previous` | Re-emit `last_search_results` as a product list |
| `order_intent` | **Adds to wishlist cart** — calls `_cart_add_product(db, session_row, last_search_results[0], qty)`. Does NOT show the payment form. Payment form is only triggered by "Place Order" text (Section 10) or `checkout_intent`. |
| `checkout_intent` | Same logic as "Place Order" (Section 10) — shows payment form with pending-order reminder, COD branching, area overrides, form template |
| `unrecognized` | Shows catalog summary with "আমি ঠিক বুঝতে পারলাম না" header |
| `system_backoff` | "একটু ব্যস্ত আছি" — circuit breaker reply, no session update |
| `product_search` | → **Search cascade** (see Sections 21–29) |

---

## Section 21 — Search Cascade: Entry + Cache Check

**File:** `app/modules/catalog/services/search/cascade.py` · `search_products()`

`search_products(db, page_id, query, category, limit=6)` is the public entry.

**Search result cache (C1):** if `SEARCH_RESULT_CACHE_ENABLED=True`, checks the
`search_cache` module by key `(query, category, min_price, max_price)`. On hit:
returns cached result immediately and emits a decision log row. On miss: runs
`_run_cascade`.

After `_run_cascade` returns a non-`"none"` result: caches the result.

Every search logs one `product_search_decision` row for analytics (tier, match_layer,
query length, has_bangla, top_score, type_gate flags).

**Query expansion (B2):** before any layer runs, `query_expansion.expand_query_cached(query)`
generates an expanded text and keyword list. When `SEARCH_PRE_EXPAND_ENABLED=True`,
expanded keywords are merged into `query_words` (original words first) so Layer 1.5
and Layer 2.5 benefit from Bangla/Banglish synonym expansion without a separate LLM call.

**Example**
```
query = "fish rui", page_id = <uuid>
→ C1 cache miss → _run_cascade("fish rui", ...)
→ expansion: expanded_keywords = ["rui fish", "rohu"] merged into query_words
```

---

## Section 22 — Search Cascade: Layer 1 (Exact Match)

**File:** `cascade.py` · lines 297–303
**Repo:** `product_search_repo.find_exact(db, page_id, normalized, ...)`

Case-insensitive equality on `product_name`. Also checks `enriched_metadata.name_bn`
(Bengali name) and `enriched_metadata.name_banglish` (Banglish transliteration).
`normalize_query_variants(normalized)` generates all three forms.

All exact matches get `score=1.0`. `_resolve_tier` is called — if multiple products
share the same exact name, they all return as `tier=choose`.

On miss → **check for hybrid branch** (Section 22a), then fall through to Layer 1.5.

**Example**
```
query = "fish - rui (1.5kg/l)"
→ find_exact → product_name ILIKE 'fish - rui (1.5kg/l)' → 1 match
→ scored = [(Fish-Rui-1.5kg, 1.0)]
→ _resolve_tier → 1 result → tier="found"
```

---

## Section 22a — Hybrid Search Short-Circuit (A3)

**File:** `cascade.py` · lines 305–316

Immediately after Layer 1, when `SEARCH_HYBRID_ENABLED=True`: the entire sequential
1.5 → 2 → 2.5 → 2.7 → 3 chain is **bypassed**. `hybrid_search.run(...)` is called
instead, combining keyword and vector signals via RRF. Returns directly.

When `SEARCH_HYBRID_ENABLED=False` (default), the documented sequential cascade
continues as described below.

---

## Section 23 — Search Cascade: Layer 1.5 (Keyword Contains)

**File:** `cascade.py` · lines 318–336
**Repo:** `product_search_repo.find_keyword_contains(db, page_id, query_words, ...)`

`query_words` = tokens ≥ 3 chars, excluding common stopwords (optionally merged with
expansion keywords from B2). The repo runs word-boundary regex (`\m...\M`) on
`product_name`, `category`, AND `semantic_text`, over-fetching `limit × 3` rows.

Results are re-ranked by `_score_keyword_match(product, query_words)`:
- `name_cat` hits score **3×** vs `semantic_text` hits
- Score = `(name_hits × 3 + sem_hits) / (total_words × 3)` → range 0–1
- Includes Bengali (`name_bn`) and Banglish (`bangla_search_terms`) fields

**Threshold guard:** `scored[0][1] >= _KEYWORD_SEMANTIC_MIN (0.34)` — if the top
result scored only 0.33 (every query word appeared only in `semantic_text`, not
in `product_name`/`category`), the layer falls through. This prevents "computer"
from returning shampoo because "computer" appears in shampoo's `semantic_text`.

On pass → `_resolve_tier` → `tier=found` or `tier=choose`. On fail → Layer 2.

**Example — pass**
```
query_words = ["fish", "rui"]
→ find_keyword_contains → [Fish-Rui-1kg, Fish-Rui-2kg, Fish-Rui-1.5kg, ...]
→ score Fish-Rui-1kg: "fish" in name (hit×3) + "rui" in name (hit×3) = 6/(2×3) = 1.0
→ top score 1.0 ≥ 0.34 → _resolve_tier
→ multiple results within CLOSE_SCORE_MARGIN (0.1) → tier="choose"
```

**Example — fall through**
```
query_words = ["computer"]
→ find_keyword_contains → [Shampoo-HairFall (computer in semantic_text)]
→ score: "computer" not in name/category → sem_hit = 1 → score = 1/(1×3) = 0.33
→ 0.33 < 0.34 → fall through to Layer 2
```

---

## Section 24 — Search Cascade: Layer 2 (Fuzzy — pg_trgm)

**File:** `cascade.py` · lines 338–344
**Repo:** `product_search_repo.find_fuzzy(db, page_id, normalized, ..., FUZZY_THRESHOLD=0.35)`

`word_similarity(query, product_name)` via pg_trgm — handles typos and partial name
matches. Post-SQL: `_is_genuine_fuzzy_match` sanity filter rejects results where the
matched product word is < 65% the length of the query word.

On match → `_resolve_tier(scored, "fuzzy", "found", limit)`. On miss → Layer 2.5.

**Example**
```
query = "sugger" (typo of "sugar")
→ word_similarity("sugger", "Sugar - White (1kg/L)") ≈ 0.56 ≥ 0.35 → match
→ tier="choose" (multiple sugar variants)
```

---

## Section 25 — Search Cascade: Layer 2.5 (Fulltext)

**File:** `cascade.py` · lines 346–374
**Repo:** `product_search_repo.find_fulltext(db, page_id, fulltext_query, ...)`

Postgres `plainto_tsquery` + `@@` against a `ts_vector` built on `semantic_text`.
When `SEARCH_PRE_EXPAND_ENABLED=True`, uses the B2-expanded text as the query.

**Keyword score gate (same as Layer 1.5):** if `query_words` is non-empty, fulltext
hits are re-scored by `_score_keyword_match`. Only if the top score ≥ 0.34 (at least
one query word appears in `product_name`/`category`) does the layer proceed. Hits that
only matched `semantic_text` (score 0.33) fall through to Layer 2.7.

If `query_words` is empty, fulltext hits are returned directly at `score=0.75` without
the gate. All returning results are assigned a fixed `score=0.75` before `_resolve_tier`.

On pass → `_resolve_tier(scored, "fulltext", "found", limit)`. On fail → Layer 2.7.

---

## Section 26 — Search Cascade: Layer 2.7 (Type Synonyms)

**File:** `cascade.py` · lines 376–393
**Repo:** `product_search_repo.find_by_type_synonyms(db, page_id, query_nouns, ...)`

Only fires for **short/vague queries** where `len(single_word_nouns) <= 2` (where
`single_word_nouns` = items in `query_nouns` that contain no space, i.e. not bigrams).
A query like "fish" or "black tea" matches the product-type GIN index on
`product_type_synonyms` (a stored array like `["fish", "seafood", "protein"]`).
A specific name like "Fish - Rui (1.5kg/L)" (which has 4+ content tokens) skips
this layer.

If the GIN lookup finds hits → `scored = [(p, 0.85)]` → `_resolve_tier`.
If the GIN lookup returns **nothing** → `catalog_type_miss = True`. This flag is used
in Layer 3 to hard-reject results for out-of-catalog product types regardless of mode.

**Example**
```
query = "do you have computer?"
→ query_nouns = ["computer"]
→ find_by_type_synonyms (GIN overlap on "computer") → no results
→ catalog_type_miss = True → fall through to Layer 3
```

---

## Section 27 — Search Cascade: Layer 3 (Adaptive Multi-Vector)

**File:** `cascade.py` · lines 395–462
**Service:** `adaptive_search.multi_vector_search(...)`

Most expensive layer. Gets (or computes + caches) an embedding vector for the
expanded query. `multi_vector_search` combines four signals via weighted RRF:

| Signal | What it matches |
|---|---|
| `score_identity` | Exact / near-exact product name match |
| `score_semantic` | Semantic similarity (embedding cosine) |
| `score_full` | Fulltext ts_vector overlap |
| `score_keyword` | Keyword hit ratio |

Returns `SearchHit` objects with `combined_score`.

**Type gate (A1):** if query has nouns (`query_nouns` non-empty) and the top hit's
`product_type_synonyms` don't overlap those nouns:

1. `catalog_type_miss=True` (Layer 2.7 found nothing → the catalog has no products of
   this type at all) → **hard reject** regardless of `SEARCH_TYPE_GATE_MODE` → `tier=none`.
2. Top hit has synonyms but none overlap query nouns — behaviour depends on
   `SEARCH_TYPE_GATE_MODE`:
   - `"penalty"` mode: subtract `_SYNONYM_GATE_PENALTY = 0.15` from `combined_score`.
     Skip penalty if query is > `_USE_CASE_QUERY_TOKENS = 5` tokens (descriptive
     use-case query). After penalty, if score < `SEMANTIC_SIMILAR_THRESHOLD (0.30)` →
     `tier=none`.
   - `"hard"` mode: reject immediately → `tier=none`.
3. Top hit has **no** synonyms at all — no penalty, proceed to `_resolve_multi_vector_hits`.

**Example — hard reject**
```
query = "computer", catalog_type_miss = True
→ top hit: Shampoo (combined_score=0.62), product_type_synonyms=["shampoo","haircare"]
→ query_nouns=["computer"], no overlap, catalog_type_miss=True → hard reject
→ return {tier: "none"}
```

---

## Section 28 — Tier Resolution

**File:** `cascade.py` · `_resolve_tier` (lines 150–161) and `_resolve_multi_vector_hits` (lines 164–192)

**`_resolve_tier`** (Layers 1, 1.5, 2, 2.5, 2.7):

All `(product, score)` pairs are sorted best-first. "Close" = within
`CLOSE_SCORE_MARGIN = 0.1` of the top score.

- `len(close) >= 2` → `tier="choose"` (show options, let user pick)
- `len(close) == 1` → `tier="found"` (or `"similar"` for fuzzy)

**`_resolve_multi_vector_hits`** (Layer 3):

- `combined_score >= 0.65` + ≥2 close → `tier="choose"`
- `combined_score >= 0.70` → `tier="found"`
- `combined_score < 0.70` → `tier="similar"`

**Example**
```
scored = [
  (Fish-Rui-500g, 1.0),
  (Fish-Rui-1kg,  1.0),
  (Fish-Rui-1.5kg, 1.0),
]
→ top = 1.0, close = all three (all within 0.1)
→ tier = "choose"
```

---

## Section 29 — Reply Building by Tier

**File:** `messenger.py` · lines 1545–1741

At the start of `product_search` handling, `_detect_target_category(db, page.id, text)`
checks the query against the page's actual category names. If exactly one category
matches, `target_category` is passed into the cascade to scope results.

After the cascade returns, the tier drives the reply template:

**`tier="choose"`** — multiple products shown:
- Results are sorted by `discount_price or price` ascending before display.
- Top 5 shown with name, effective price, post link.
- `_CHOOSE_HINT` appended: "পণ্য যোগ করতে লিখুন: পণ্যের নাম (পরিমাণ)" — not "Add Wishlist".
- `set_last_search_results(db, psid, page.id, _display)` saves these 5 products.

**`tier="found"`** — single confident match:
- `_build_product_reply(p, header, lang)` renders the product card (name, original price,
  discount price with 🎉, stock count, post link).
- `_WISHLIST_HINT` appended: "উইশলিস্টে যোগ করতে: Add Wishlist" + "অর্ডার দিতে: Place Order".
- `set_last_search_results` saves this 1 product.

**`tier="similar"`** — close but not exact:
- Same product card with hedging header "এটা কি খুঁজছেন? 🔍".
- `_WISHLIST_HINT` appended.

**`tier="none"`** — not found, four sub-paths:
1. **Budget-only** (no product name, has price constraints): `find_cheapest_for_page` →
   show up to 5 cheapest in range. If none within range, show the single absolute
   cheapest item in the catalog with a "budget a little higher?" prompt.
2. **Named-product + budget, product exists outside budget**: re-searches without price
   filter → shows the out-of-budget alternatives with a "budget higher?" prompt.
3. **Named-product + no budget + `target_category` detected**: `list_products_by_category`
   → shows what IS available in that category.
4. **Named-product + no budget + no category**: shows catalog summary with
   "এই মুহূর্তে এই পণ্যটি আমাদের কাছে নেই" header.

**Example**
```
tier="choose", results=[Fish-Katla-500g ৳141, Fish-Pangas-500g ৳148, Fish-Rui-1kg ৳305, ...]
→ sort by price → Katla-500g first
→ reply:
  "হ্যাঁ, আমাদের কাছে আছে! 😊 এই মুহূর্তে পাওয়া যাচ্ছে:
  - Fish - Katla (500g/ml) (৳141 ~৳148~ 🎉)
  - Fish - Pangas (500g/ml) (৳148 ~৳156~ 🎉)
  ..."
  + _CHOOSE_HINT
```

---

## Section 30 — Message Delivery

**File:** `messenger.py` · `send_text_message(sender_psid, message_text, page_id, access_token)`

All replies go through a single function. Messages longer than `_MSG_CHAR_LIMIT = 1900`
chars are split into multiple chunks by `_split_message()` (splits on newlines first,
then hard-cuts at the limit). A separate HTTP POST is made per chunk.

Each chunk POSTs to:
```
https://graph.facebook.com/v25.0/{page_id}/messages
```
with body:
```json
{"recipient": {"id": "<psid>"}, "messaging_type": "RESPONSE", "message": {"text": "<chunk>"}}
```
and query parameter `access_token=<page_access_token>`.

After each **successful** send (HTTP 200):
1. `convo_log.record_outbound(chunk, kind="text")` — writes the outbound log entry.
2. `_log_outbound_if_enabled(page_id, recipient_psid, chunk)` — appends to the per-page
   conversation log file if the admin toggle is on.
3. `_decrement_message_count(page_id)` — decrements `messages_remaining` on the
   `PageAccount` row. When the balance hits 0, triggers the `active → halted`
   transition and auto-disables `page.llm_enabled`.

---

## Full Flow Summary

```
Facebook Webhook
 │
 ├─ Section 1:  Extract sender_psid, skip echo
 ├─ Section 2:  Page lookup + convo_log.start_event
 ├─ Section 3:  LLM gate check (Redis snapshot: llm_activation + subscription state)
 │              → inline grace transition on expiry
 │              → log anchor cost on pass
 ├─ Section 4:  URL-first short-circuit → cart check → return if URL matched or no-match
 ├─ Section 5:  Attachment redirect (language-aware, per-attachment loop) → return
 │
 │  [text message path]
 ├─ Section 6:  Order form parser (S8.M10) → return if form signal detected
 ├─ Section 7:  Query rewriter (B1, if enabled) + append recent_turns
 ├─ Section 8:  Session follow-up resolution → return if matched
 ├─ Section 9:  "Add Wishlist" command (3 branches) → return
 ├─ Section 10: "Place Order" command (COD branch, pending reminder, area overrides) → return
 ├─ Section 11: Budget follow-up → return if pure price-only message
 ├─ Section 12: 11-digit order code lookup (Luhn, all tokens) → return if matched
 ├─ Section 13: Stage 0a — ProductName (N) handler (update/remove/add) → return
 ├─ Section 14: Stage 0b — pure digit guard → return
 │
 ├─ Section 15–19: Intent Classification cascade
 │    Stage -1:  Seed table (pg_trgm, threshold=0.35) — includes switch_to_english
 │    Stage 0:   Exact cache (string equality)
 │    Stage 1:   Embedding cache (cosine ≥ 0.85, excludes product/order/checkout/complaint)
 │    Stage 1.5: Unrecognized cache (single-word only)
 │    Stage 2:   LLM gpt-4o (+ purchase-signal guard, fallback to product_search on error)
 │
 ├─ Section 20: Intent → handler routing
 │    order_intent   → cart add (NOT payment form)
 │    checkout_intent → payment form (same as Place Order)
 │    business_info  → second LLM call (gpt-4o-mini)
 │
 │  [product_search path]
 ├─ Section 21: Search cache check (C1) + query expansion (B2)
 ├─ Section 22: Layer 1 — Exact match
 ├─ Section 22a: Hybrid short-circuit (SEARCH_HYBRID_ENABLED) → bypasses 1.5–3
 ├─ Section 23: Layer 1.5 — Keyword contains + score ≥ 0.34
 ├─ Section 24: Layer 2 — Fuzzy pg_trgm (threshold=0.35)
 ├─ Section 25: Layer 2.5 — Fulltext + keyword gate ≥ 0.34
 ├─ Section 26: Layer 2.7 — Type synonyms (GIN, ≤2 single-word nouns)
 ├─ Section 27: Layer 3 — Adaptive multi-vector + type gate A1
 │              (penalty vs hard mode; catalog_type_miss → hard reject always)
 ├─ Section 28: Tier resolution (found / choose / similar / none)
 ├─ Section 29: Reply building by tier + target_category anchor + WISHLIST/CHOOSE hints
 └─ Section 30: Message delivery (Graph API v25.0, split at 1900 chars,
                record_outbound + _decrement_message_count per chunk)
```
