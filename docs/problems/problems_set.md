# Nuronixis — Problem Set (Session 2026-09-02)

> Source: `logs/pageone/27289540357383236/conversations.jsonl`
> Session date: 2026-09-02 | Analyst review: 2026-09-02

---

## Classification

Each issue is marked as one of:

- **BUG** — something was working or instructed to work and it does not
- **MISSING FEATURE** — system works as coded; new behaviour is needed
- **NOT A PROBLEM** — looks wrong but is correct or acceptable behaviour

---

## Issues

---

### Issue 1 — Quantity update format is broken

**Classification: BUG**
**Severity: Critical**
**Log turns: 15–16, 17–18, 27–28**

The bot itself tells users to update wishlist quantities by writing `ProductName (new_number)`. When the user sends exactly that format, the system responds with:

> "এই পণ্যটি ইতিমধ্যে উইশলিস্টে আছে (×1)। পরিমাণ পরিবর্তন করতে লিখুন: `Apples - Green (1kg/L) (নতুন_সংখ্যা)`"

It instructs the user to do what they already did. The quantity is never updated. The user tried three times across two products (`Apples - Green (1kg/L) (5)` twice, `Biscuits - Butter (500g/ml) (5)` once) and failed every time.

**Root cause:** The `ProductName (N)` format is classified as `order_intent` by the LLM. The `order_intent` handler checks if the item is already in the wishlist and if so says "already exists" — it never runs the quantity-update path. The pre-intent Stage-0 parser for the update format is either absent or not matching before intent classification fires.

**Expected behaviour:** `ProductName (N)` where N ≥ 1 → set that item's wishlist quantity to N. `ProductName (0)` → remove item. This should run at Stage 0 before the LLM is called.

---

### Issue 2 — Bare phone number triggers order_intent and adds a product to the wishlist

**Classification: BUG**
**Severity: Critical**
**Log turns: 35–36, 47–48**

After completing an order, the user typed `1339315497` (their phone number, copied from the just-submitted order form). Both times:

- Intent path: `intent:order_intent` (`used_llm: true`)
- Result: **Biscuits - Butter (500g/ml) added to wishlist**

The LLM interprets a standalone 10-digit number as a quantity signal (the intent prompt lists "a quantity number" as a purchase signal). It then resolves the product from session context (last found product was Biscuits - Butter). This caused a ghost second order: because the biscuit landed in the post-order wishlist, a subsequent "place order" created a second unintended order (ID `94091755259`).

**Root cause:** No guard against digit-only input before LLM classification. A message that is purely numeric and is not an 11-digit order ID should never reach `order_intent`.

**Expected behaviour:** Bare numeric input that is not an order ID and not in `ProductName (N)` format → `off_topic` or a neutral prompt asking the user to clarify.

---

### Issue 3 — Ordinal follow-up ("second one") fails after a single-item found result

**Classification: BUG**
**Severity: Medium**
**Log turns: 20–24**

- Turn 20: Budget search returned 5 biscuits. `last_search_results` = all 5.
- Turn 22: User sent `Biscuits - Butter (500g/ml)` → `tier=found` → `last_search_results` **overwritten with just that 1 product**.
- Turn 23: User sent "alsoi want the second one form the biscuit list".
- `try_resolve_followup` found "second one" → ordinal index 1 → tried `products[1]` on a 1-item list → `IndexError` → returned `None`.
- Fell through to LLM → `product_search` → vector search → returned "Biscuits - Butter" as `tier=similar`.

The user got the right product name by accident (Biscuits - Butter is index 1 in the original list), but via the wrong path and without a full product card. The ordinal resolution failed silently.

**Root cause:** A `tier=found` result with a single item overwrites `last_search_results`, destroying the multi-item list the user was still referring to. The session should keep the most recent multi-item list alive until a new multi-item search replaces it.

**Expected behaviour:** "Second one" resolves against the last multi-item list (the 5-biscuit budget search at turn 20), returns item at index 1 via `try_resolve_followup` with `tier=found`.

---

### Issue 4 — tier=none response shows no products

**Classification: MISSING FEATURE**
**Severity: Medium**
**Log turns: 5–6, 7–8, 9–10, 45–46**

When a product is not found the response is:

> "এই মুহূর্তে এই পণ্যটি আমাদের কাছে নেই... আমরা বিক্রি করি: Grocery। পেজে ঘুরে আসুন"

The system works as coded — this is not a regression. However the expected flow described for this project is:

1. Not found but we carry the same category → list same-category products and prompt the user to follow up
2. Not found, unrelated category entirely → redirect to page + show top 5 selling OR top 5 cheapest products from the full catalog

Neither fallback is implemented. The `tier=none` handler only emits the redirect message.

The `catalog_overview` response (turn 4) has the same gap — "what do you have?" answers with just "আমরা বিক্রি করি: Grocery" and a link, with no categories or sample products shown.

---

### Issue 5 — Order submission logged with path null

**Classification: NOT A PROBLEM**
**Severity: None**
**Log turns: 34, 44**

Order form submissions show `"path": null` in the log. Order processing runs through a dedicated form-parser outside the normal intent dispatch, so there is no intent path to assign. The order is created correctly; the null only affects analytics readability.

If path tracking is wanted, the fix is one line — assign a hardcoded string like `"order:submitted"` in the form handler. This is a cosmetic logging preference, not a functional problem.

---

## Summary

| # | Issue | Classification | Severity |
|---|---|---|---|
| 1 | Quantity update format (`ProductName (N)`) does nothing | BUG | Critical |
| 2 | Phone number adds last product to wishlist via order_intent | BUG | Critical |
| 3 | Ordinal follow-up ("second one") fails after single-item found result | BUG | Medium |
| 4 | tier=none / catalog_overview show no products | MISSING FEATURE | Medium |
| 5 | Order submission path is null | NOT A PROBLEM | — |



====================================================
