# Nuronixis Chatbot — Problems & Solution Proposals

> Source: `logs/pageone/27289540357383236/conversations.jsonl`
> Session date: 2026-08-31 | Analyst review: 2026-08-31

---

## Foundational Design Changes

Three core changes cascade through and auto-resolve multiple problems. Every problem below is annotated with what it needs beyond these three.

### FD1 — LLM sees last 3 conversation turns (not 5)

`recent_turns` in `session_context` is fixed at **3 turns** (3 inbound + 3 outbound pairs). The LLM classifier receives these on every Stage 2 call. This gives the LLM enough context to understand follow-ups ("show me cheaper ones", "same price") without carrying stale context from too far back.

**Update required everywhere in the codebase:** change the rolling-window size from 5 to 3. Search for the constant or the slice that trims `recent_turns`.

**What this auto-resolves:** gives the LLM the context it needs to extract budget fresh per query (FD2), understand product follow-ups, and classify intent correctly without relying on stored state.

---

### FD2 — Budget is never stored; LLM extracts it fresh from recent_turns per query

Remove `save_session_budget()`, `get_session_budget()`, and all `session_context["budget"]` reads/writes. Budget is extracted fresh on every query:

- **Stage 0/1 (no LLM):** `extract_price_constraints(current_message)` — regex on the current message only.
- **Stage 2 (LLM):** Add `budget_min: float | null` and `budget_max: float | null` to the LLM output schema. The LLM sees `recent_turns` (3 turns) + current message and returns these when contextually appropriate. It decides whether a prior price range still applies or not.

Budget used for that one query → discarded. Never written to session.

**What this auto-resolves:** P1 (stale budget), P3's second failure mode (stale budget applied to mis-classified intent).

---

### FD3 — Product resolution then wishlist-first lookup, before any search

Every inbound message that could refer to a product follows a single unified resolution pipeline:

```
Step 1 — Resolve the product identity
  ├── Message contains a URL?
  │     YES → DB lookup by link slug/URL → get product record (id + name + price)
  │     NO  → Extract candidate product name from message text
  │
Step 2 — Wishlist-first check (same for both paths)
  ├── Fuzzy-match resolved product name against items in session_context["cart"] (≥ 0.90)
  │     MATCH → show that product's current wishlist state + Wishlist Command Protocol options
  │             (no DB search needed, no budget filter, no wrong variant possible)
  │     NO MATCH → proceed to normal database search cascade
```

**Link resolution detail:**
When the message contains a URL, do a single exact lookup against the `post_link` column in the products table:
```sql
SELECT * FROM products WHERE post_link = '<url>'
```
If found → you have the product record (name, price, id). Run Step 2 (wishlist check) with that name — identical to the typed-name path from this point forward.
If not found → treat the message as an unrecognised query.

No slug extraction, no URL parsing, no special handling — a link is just another way to arrive at a product record. Once the record is in hand, everything is the same as searching by name.

This unifies `post_link_match` and the normal product lookup into one pipeline. There is no longer a separate `post_link_match` handler branch.

**What this auto-resolves:**
- P2 for any product already in the wishlist (no DB search = no budget filter = no wrong variant)
- P5 for products already in the wishlist (intercepted before `_cart_add_product()`)
- P6's main trigger (re-add of existing item caught before it reaches cart logic)
- P10 (`post_link_match` missing Add Wishlist / Place Order prompts) — since link-resolved products now go through the same product card display as typed-name matches, which already include the prompts

---

### FD4 — Wishlist Command Protocol (embedded in every wishlist message)

Every wishlist display appends an instruction footer:

```
🛒 উইশলিস্ট (3 টি পণ্য):
• Onions - Local Red (5kg/L) — ৳317
• Onions - Imported (1kg/L) — ৳69 × 10 = ৳690
• Noodles - Masala (60g/ml) — ৳31 × 2 = ৳62

মোট: ৳1069

আরও পণ্য খুঁজুন, বা 'Place Order' লিখে অর্ডার দিন।

✏️ পরিমাণ বাড়াতে/কমাতে:  ProductName (new_qty)
🗑️ পণ্য মুছতে:             ProductName (0)
```

**Parser (Stage 0, before intent classification):**
```
regex per line: ^(.+?)\s*\((\d+)\)\s*$
```
- Split message by newlines, apply regex to each line
- Fuzzy-match captured product name against cart items (≥ 0.85)
- qty=0 → remove; qty≥1 → set absolutely (never increment)
- Multiple lines processed in one pass
- Zero regex matches on any line → fall through to normal intent classification

Quantity is always **absolute** — `Name (3)` sets to 3 whether the current qty is 1 or 10.

**What this auto-resolves:** P7 (multi-item quantity update — send multiple lines), P8 (cart modify multi-step flow — no flow needed), individual-item remove from P9.

---

## Problems

---

### P1 — Price Range Filter Persists Across New Queries

**Severity:** Critical | **Log lines:** 18–25, 47–48
**Root cause:** `get_session_budget()` reads stored budget and applies it to every subsequent query with no judgment about relevance.
**Resolved by:** FD2 entirely. No additional fix needed beyond deleting the budget storage functions.

---

### P2 — Price Filter Returns Wrong Product Variant on Exact Name

**Severity:** Critical | **Log lines:** 28–30
**Root cause:** EXACT tier match found but budget filter eliminates it; system falls through to FUZZY and returns wrong size variant. A second `post_link_match` handler also fires, sending two responses.

**After FD2 + FD3:**
- FD2 removes stale budget from session — the lingering budget that caused the wrong variant is gone.
- FD3 catches exact-name messages where the product is already in the wishlist — shows wishlist state directly, no DB search.
- For products NOT in the wishlist: the EXACT tier must still bypass budget as a safety net.

**Remaining fix — in `cascade.py`:**
```
if exact_match_found:
    return exact_match   # skip budget check entirely
else:
    apply budget to keyword/fuzzy/adaptive tiers
```

**Remaining fix — double response:** Add a `response_sent` flag per incoming message in the handler dispatch. First handler to send a reply sets it; all others skip.

| Scenario | Behaviour |
|---|---|
| Exact name, product in wishlist | FD3: wishlist state shown directly, no DB |
| Exact name, product NOT in wishlist, price outside budget | EXACT tier bypass: shown regardless of budget |
| Exact name, not in catalog | Falls to FUZZY; budget applies there |
| Post link pasted | Resolved by link; no budget applied |

---

### P3 — Price-Budget Query Misclassified as `order_intent`

**Severity:** Critical | **Log lines:** 20–21
**Root cause:** LLM sees "I want milk under 100 taka" → returns `order_intent` because "I want" is a strong purchase signal. Price qualifier ignored. Code then applies stale budget to the wrong intent.

**After FD2:** The stale budget no longer exists, so the second failure (applying old budget) is gone.
**Still needed:** The mis-classification itself must be caught before Stage 0.

**Fix — price-qualifier guard (runs before everything, zero LLM cost):**
```python
# In classify_intent(), first line:
budget = extract_price_constraints(text)
if budget.get("min_price") or budget.get("max_price"):
    return IntentResult(intent="product_search", budget=budget)
```

If the current message contains any price qualifier → always `product_search`. Price qualifiers are unambiguous: a message with "under 100 taka" is a search query, never a buy instruction.

| Input | Classification |
|---|---|
| "I want milk" | LLM → `order_intent` (guard doesn't fire) |
| "I want milk under 100 taka" | Guard → `product_search`, budget_max=100 |
| "I want 3 packets of milk" | LLM → `order_intent`, qty=3 |
| "milk under 50?" | Guard → `product_search`, budget_max=50 |
| "I want to order milk under 100" | Guard → `product_search` (price wins) |

---

### P4 — Duplicate Concurrent Responses (Race Condition)

**Severity:** High | **Log lines:** 9–11 (two responses at 09:14:22.652Z and 09:14:22.872Z)
**Root cause:** Meta webhook retries deliver the same event twice. Both deliveries are processed and both produce a response.
**Not auto-resolved by any FD.**

**Fix — idempotency dedup keyed on `message.mid`:**
Before processing any inbound message:
1. Check DB or Redis for `mid`.
2. If exists → drop silently, return 200.
3. If new → write with TTL=120s → process.

```sql
-- DB approach (no Redis needed):
CREATE TABLE processed_message_ids (
    mid TEXT PRIMARY KEY,
    received_at TIMESTAMPTZ DEFAULT now()
);
-- Cleanup: DELETE WHERE received_at < now() - interval '10 minutes' (run via pg cron or on each insert)
```

If Redis is available: `SET mid EX 120 NX` — atomic, O(1).

| Scenario | Behaviour |
|---|---|
| Meta retries webhook (same `mid`) | Second delivery dropped |
| Two different users, same text | Different `mid` → both processed |
| Same user sends same text twice | Different `mid` → both processed |
| Dedup store down | Log warning, process anyway |

---

### P5 — "I want [product name]" Silently Adds to Wishlist

**Severity:** High | **Log lines:** 59–62
**Root cause:** `order_intent` handler calls `_cart_add_product()` regardless of whether the user used explicit buy language.

**After FD3:** If the product is already in the wishlist, FD3 intercepts the message and shows the wishlist state — `_cart_add_product()` is never reached for that case.

**Still needed for products NOT in the wishlist:** Split `order_intent` into two sub-cases:

- **Explicit buy signal present** (নেব/নিব/কিনব/buy/order/নিতে চাই/দাও/take/confirm): → add to wishlist, show updated cart.
- **"I want" without explicit buy signal**: → show product detail card with Add Wishlist and Place Order prompts. Do NOT auto-add.

| Input | FD3 applies? | Behaviour |
|---|---|---|
| "I want Noodles" — Noodles in wishlist | Yes | Wishlist state shown; update/remove instructions given |
| "I want Noodles" — Noodles NOT in wishlist | No | Product card shown, no auto-add |
| "Noodles kinbo" | No | Add to wishlist |
| "I want 3 packets of Noodles" — not in wishlist | No | Product card shown with qty=3 noted |

---

### P6 — Wishlist Quantity Doubles on Re-trigger

**Severity:** High | **Log lines:** 10–11, 33–34, 61–62, 67–68, 71–72
**Root cause:** `_cart_add_product()` always increments qty by 1; no check for existing cart membership.

**After FD3:** If user types the exact product name when it's in the wishlist, the message is intercepted before reaching `_cart_add_product()`. The re-add trigger via "Add Wishlist" is the remaining surface.

**Remaining fix in `_cart_add_product()`:**
- Item NOT in cart + "Add Wishlist" → add with qty=1.
- Item already in cart + "Add Wishlist" → do NOT increment. Reply: "এই পণ্যটি ইতিমধ্যে উইশলিস্টে আছে (×N)। পরিমাণ পরিবর্তন করতে: `ProductName (new_qty)`"

| Input | Item in cart? | Behaviour |
|---|---|---|
| "Add Wishlist" | No | Add with qty=1 |
| "Add Wishlist" | Yes (×2) | Inform user, show update syntax; do not increment |
| `ProductName (5)` | Yes or No | Wishlist Command Protocol handles absolutely |

---

### P7 — Multi-Item Quantity Update / P8 — Cart Modify Flow

**Both resolved by FD4 (Wishlist Command Protocol).** No separate fix needed.

The `cart_modify` intent and its handler are retired entirely. Users manage quantities by typing `ProductName (qty)` or `ProductName (0)` — the instructions are always visible in the wishlist message.

---

### P9 — No Wishlist Clear Functionality

**Severity:** High | **Log lines:** 14–15
**Individual item removal:** resolved by FD4 (`ProductName (0)`).
**Full clear still needs its own handler.**

**Fix — Stage 0 keyword handler (before LLM):**
```
Triggers: "clear wishlist", "clear cart", "reset wishlist", "remove all",
          "উইশলিস্ট মুছো", "সব বাদ দাও", "তালিকা পরিষ্কার করো"
```
- Cart empty → "উইশলিস্ট ইতিমধ্যে খালি।"
- Cart has items → clear immediately → "✅ উইশলিস্ট পরিষ্কার হয়েছে।"
- Pending order exists → clear wishlist, note: "আপনার অর্ডার (ID) আলাদা থাকবে।"

No confirmation step — keep it fast.

---

### P10 — `post_link_match` Response Missing Add Wishlist / Place Order Prompts

**Severity:** Medium | **Log lines:** 29–30
**Root cause:** `post_link_match` response template omits the action-prompt footer.
**Auto-resolved by FD3.**

FD3 unifies link resolution into the same pipeline as typed-name lookups. The separate `post_link_match` handler is retired — a pasted link goes through Step 1 (slug→product DB lookup) then Step 2 (wishlist check), and if not in wishlist shows the standard product card which already includes the Add Wishlist / Place Order prompts.

No template fix needed. The `post_link_match` handler is deleted as part of the FD3 implementation (see Cleanup Checklist).

---

### P11 — Product List Gives No "More Results" Hint

**Severity:** Medium | **Log lines:** 26–27
**Root cause:** `search_products()` returns max 5 results with no `total_count`. Handler cannot know if more exist.
**Not auto-resolved by any FD.**

**Fix:** Add `total_count` to `search_products()` return value:
```python
return {"results": [...], "tier": "choose", "total_count": 47}
```

If `total_count > len(results)`, append footer to the response:
```
📦 আরও {total_count - 5} টি পণ্য আছে।
বাজেট বা ধরন বললে আরও ভালো খুঁজে দেব, অথবা সরাসরি নাম লিখুন।
```

| Scenario | Behaviour |
|---|---|
| ≤5 results total | No footer |
| >5 results total | Footer with remaining count |
| Budget-filtered, 5 of 12 shown | "আরও 7 টি পণ্য এই দামে আছে।" |

---

### P12 — Order Confirmation Says "2–4 Hours" Instead of "24 Hours"

**Severity:** Medium | **Log lines:** 44–46
**Root cause:** Hardcoded string `"২–৪ ঘন্টার মধ্যে"` in the place_order confirmation template.
**Not auto-resolved by any FD.**

**Fix:** `"২–৪ ঘন্টার"` → `"২৪ ঘন্টার"`. Search entire codebase including IntentCache rows.

---

### P13 — Order Status Shows Only the First Product

**Severity:** Medium | **Log lines:** 87–95
**Root cause:** `order_status_lookup` reads `order.product_name` (single column) instead of joining all OrderItem rows.
**Not auto-resolved by any FD.**

**Fix:** JOIN all OrderItems in the status query:
```python
items = db.query(OrderItem).filter(OrderItem.order_id == order.id).all()
```

**Response format:**
```
🧾 অর্ডার আইডি: 86734686362
পণ্যসমূহ:
  • Onions - Local Red (5kg/L) — ৳317 × 1
  • Onions - Imported (1kg/L) — ৳69 × 10
  • Noodles - Masala (60g/ml) — ৳31 × 2
মোট: ৳1076
স্ট্যাটাস: যাচাইয়ের অপেক্ষায়
```

| Scenario | Behaviour |
|---|---|
| Single item | Same list format, one line |
| 10+ items | Show all, no truncation |
| Item removed from catalog post-order | Show name from OrderItem snapshot |
| Order not found | "এই অর্ডার আইডি পাওয়া যায়নি।" |
| Order belongs to different PSID | Deny — always filter by PSID + order_id |

---

### P14 — Admin Order-Approval Messages Not Logged

**Severity:** Medium | **Log lines:** 97–98
**Root cause:** `_notify_customer_of_review()` in `page.py` calls `send_text_from_page()` but never calls `log_outbound()`.
**Not auto-resolved by any FD.**

**Fix:** After `send_text_from_page()` in `_notify_customer_of_review()`:
```python
try:
    await log_outbound(
        page=page, psid=order.psid, text=message,
        intent="admin:order_approved",  # or "admin:order_rejected"
        used_llm=False, cost_usd=0,
    )
except Exception:
    pass  # never block message delivery for a logging failure
```

Apply the same to the rejection path. Respect `page.conversation_log_enabled`.

---

### P15 — Wishlist Never Expires

**Severity:** Medium
**Root cause:** Cart in `session_context` persists indefinitely.

**Fix — lazy expiry, no background job:** The session row is loaded at the start of every message handler. Before intent processing:

```python
cart = _get_cart(session_row)
if cart:
    gap = datetime.utcnow() - session_row.updated_at
    if gap.total_seconds() >= 86400 or not session_row.recent_turns:
        _clear_cart(db, session_row)  # silent, no notification
```

- Uses `session.updated_at` (already exists, updated on every message) — no new fields.
- `recent_turns` empty + non-empty cart = always stale → also clear.
- No notification to user. A user returning after 24h is starting fresh; telling them "your wishlist was cleared" is noise.
- No background worker needed.

| Scenario | Behaviour |
|---|---|
| Cart non-empty, >24h gap | Cleared silently before processing |
| Cart non-empty, <24h gap | Preserved |
| Cart empty | Guard skips |
| `recent_turns` empty, cart non-empty | Cleared silently |
| Pending order, stale cart | Clear cart — order and cart are independent after `_clear_cart` runs at order creation |

---

## Cleanup Checklist

> Every old piece of code replaced by the above must be deleted in the same commit. Dormant code that contradicts new behaviour is worse than no code.

---

### ✅ FD1 — Update `recent_turns` window from 5 to 3

| What | File | Status |
|---|---|---|
| `[-4:]` → `[-3:]` in LLM message builder | `intent.py:341` | ✅ done |
| `[-4:]` → `[-3:]` in session turn append | `messenger.py:844` | ✅ done |
| Comment updated from "Cap at last 5" to "Cap at last 3" | `messenger.py` | ✅ done |

---

### ✅ FD2 — Remove session budget storage

| What to delete | File | Status |
|---|---|---|
| `save_session_budget()` | `intent.py` | ✅ deleted |
| `clear_session_budget()` | `intent.py` | ✅ deleted |
| `get_session_budget()` | `intent.py` | ✅ deleted |
| `intent.save_session_budget(...)` call site | `messenger.py` | ✅ deleted |
| `intent.get_session_budget(...)` call site + fallback block | `messenger.py` | ✅ deleted |
| `intent.clear_session_budget(...)` call site at order creation | `messenger.py` | ✅ deleted |
| Category-switch `clear_session_budget` block | `messenger.py` | ✅ deleted |

**One-time DB cleanup (run once on production after deploy):**
```sql
UPDATE conversation_session
SET session_context = session_context - 'budget'
WHERE session_context ? 'budget';
```

---

### ✅ FD3 — Deprecate and remove the existing standalone link handler

| What | File | Status |
|---|---|---|
| `tier=post_link_match` log path → `tier=found` | `messenger.py` | ✅ done |
| Wishlist-first check added after URL→product DB lookup | `messenger.py` | ✅ done |
| Wishlist state reply (with Wishlist Command Protocol) when product already in cart | `messenger.py` | ✅ done |
| Standard product card (`_build_product_reply`) when product not in cart | `messenger.py` | ✅ done (was there, early-return preserved) |

**After:** a pasted product URL → `WHERE post_link = url` DB lookup → wishlist-first check → if already in cart shows wishlist state + Wishlist Command Protocol instructions; if not in cart shows standard product card with Add Wishlist / Place Order prompts.

---

### ✅ FD4 — Retire `cart_modify` intent

| What to delete | File | Status |
|---|---|---|
| `cart_modify` handler branch in intent dispatch | `messenger.py` | ✅ deleted |
| `"cart_modify"` from `VALID_INTENTS` set | `intent.py` | ✅ deleted |
| `"cart_modify"` description from LLM system prompt | `intent.py` | ✅ deleted |
| `cart_modify`-only JSON fields (`action`, `product_reference`, `new_quantity`) from LLM prompt | `intent.py` | ✅ deleted |
| `"cart_modify"` from no-cache exclusion list (×2 places) | `intent.py` | ✅ deleted |
| `"pending_flow"` key — was never implemented, nothing to delete | — | ✅ n/a |

**DB cleanup (run once on production after deploy):**
```sql
DELETE FROM intent_cache WHERE intent = 'cart_modify';
```

---

### ✅ P5/P6 — Remove unconditional add-to-cart; no-increment-if-exists

| What | File | Status |
|---|---|---|
| `_cart_add_product()` return type changed from `list` → `(list, bool)` tuple | `messenger.py` | ✅ done |
| `qty += 1` increment removed; returns `(cart, False)` when item already exists | `messenger.py` | ✅ done |
| "Add Wishlist" handler updated to unpack tuple; shows "already in wishlist" message on `was_added=False` | `messenger.py` | ✅ done |
| `order_intent` handler updated to unpack tuple; shows "already in wishlist" message on `was_added=False` | `messenger.py` | ✅ done |
| Both "already in wishlist" replies include Wishlist Command Protocol instructions | `messenger.py` | ✅ done |

---

### ✅ P12 — Remove hardcoded "২–৪ ঘন্টার" string

| What | Status |
|---|---|
| `messenger.py` place_order confirmation — `২–৪` → `২৪` | ✅ done |
| Admin panel templates | ✅ no instances found |
| IntentCache rows | ✅ run: `SELECT * FROM intent_cache WHERE response_text LIKE '%২–৪%';` to confirm clean |

---

### ✅ P13 — Remove single-product order status formatter

| What | Status |
|---|---|
| `_format_order_status_reply()` — `order.items[0]` single-item read replaced with full `order.items` loop | ✅ done |
| `পণ্য: X` single-line template replaced with `পণ্যসমূহ:` multi-item list | ✅ done |
| `order.product_name` DB column — left in place (written at order creation), no longer read for status display | ✅ confirmed |

---

### ✅ P15 — Remove wishlist expiry notification and any cart TTL field

| What | Status |
|---|---|
| "উইশলিস্ট স্বয়ংক্রিয়ভাবে মুছে গেছে" notification string | ✅ was never added — nothing to remove |
| `cart_updated_at` key in `session_context` | ✅ was never added — nothing to remove |
| Background job / cron / worker for cart expiry | ✅ was never implemented — nothing to remove |

---

## Summary Table

| # | Problem | Severity | Auto-resolved by | Own fix still needed |
|---|---|---|---|---|
| P1 | Price range filter persists | Critical | FD2 entirely | No |
| P2 | Wrong product variant on exact name | Critical | FD2 (no stale budget) + FD3 (wishlist-first for known items) | EXACT tier bypass in `cascade.py` as safety net; double-response `response_sent` flag |
| P3 | Price-budget query misclassified as `order_intent` | Critical | FD2 (removes stale budget failure) | Stage-0 price-qualifier guard |
| P4 | Duplicate concurrent responses | High | — | Message-ID idempotency dedup |
| P5 | "I want [product]" silently adds to wishlist | High | FD3 (for products already in wishlist) | Explicit-buy-signal check for new products |
| P6 | Wishlist quantity doubles on re-trigger | High | FD3 (intercepts re-add of known items) | `_cart_add_product()` no-increment-if-exists |
| P7 | Multi-item quantity update | High | FD4 entirely | No |
| P8 | Cart modify flow loses context | High | FD4 entirely | No |
| P9 | No wishlist clear functionality | High | FD4 (individual remove) | "Clear wishlist" Stage-0 keyword handler |
| P10 | `post_link_match` missing action prompts | Medium | FD3 entirely | No — `post_link_match` handler retired |
| P11 | Product list gives no "more results" hint | Medium | — | Return `total_count` from `search_products()` |
| P12 | Confirmation says "2–4 hours" | Medium | — | Text fix |
| P13 | Order status shows only first product | Medium | — | JOIN all OrderItems |
| P14 | Admin approval messages not logged | Medium | — | `log_outbound()` in `_notify_customer_of_review()` |
| P15 | Wishlist never expires | Medium | — | Lazy expiry guard using `session.updated_at` |
