# DEVELOPMENT.md — Nuronixis Backend Conventions

Read this before you add a new file, a new string, or a new service. It documents the rules the codebase already follows so future work stays consistent.

Not a tutorial — a rulebook. Every section is a "where does X go?" answer.

---

## 1. Git workflow

We use **git-flow**. Nothing merges to `develop` from a feature-less branch.

1. Cut a branch off `develop`:
   ```
   git checkout develop
   git checkout -b feature/<slug>   # or bugfix/<slug>, hotfix/<slug>
   ```
2. Work on the branch. Commit as you go — do **not** leave uncommitted work sitting on a feature branch.
3. Commit messages: single line, format `type(scope): summary`. Examples:
   - `feat(bot/messages): add MessageRegistry with JSON-backed templates`
   - `refactor(bot/messenger): externalize hardcoded Bangla strings`
   - `fix(orders): idempotent form re-submit`
   - No multi-paragraph bodies. No `Co-Authored-By` trailers.
4. Group commits by concern. A refactor + a bugfix in the same branch should be two commits.
5. When work is done, merge back with `--no-ff` and delete the branch:
   ```
   git checkout develop
   git merge --no-ff feature/<slug>
   git branch -d feature/<slug>
   ```
6. `main` is production. Never commit directly. Only merges from `develop` reach it, and only when explicitly requested.

---

## 2. Where files live

### 2.1 JSON config → `backend/config/`
All JSON — config, static content, message catalogs — lives at `backend/config/<name>.json`. Never scattered under `app/modules/**`.

Existing files:
| File | Purpose |
|---|---|
| `config/bot_messages.json` | Bot user-facing message templates (loaded via `MessageRegistry`) |

**How to load** (same pattern any new config file should follow):
```python
from pathlib import Path

# From wherever your loader module lives, count .parent up to backend/:
_CONFIG_PATH = Path(__file__).resolve().parent.parent.parent / "config" / "your_file.json"
```

Note: there is no `config/subscription_packages.json` anymore — BundlePacks (subscription
plans) are no longer auto-seeded on startup. Create them from the admin panel
(Subscription Packages), where the live cost calculator shows real cost/margin
before a price is set. Auto-seeding fixed guesses on every fresh install stopped
making sense once that calculator existed — it was also idempotent-insert-only,
so a wrong seeded value (this happened — see `bundle_pack_service._auto_ratio`)
stuck around forever until manually fixed in the admin panel.

### 2.2 Docs → `backend/docs/`
- `docs/architecture/` — design docs
- `docs/plan/` — active plans
- `docs/runbooks/` — operational procedures
- `docs/reports/` — HTML reports (must be dark-theme by default; see `backend/CLAUDE.md`)
- `docs/DEVELOPMENT.md` — this file

### 2.3 Runtime data / logs → gitignored
`logs/messages.jsonl` and similar grow-forever files are gitignored. Never commit them.

### 2.4 `.env` → never touched
Read-only. See `backend/CLAUDE.md`.

---

## 3. User-facing messages → MessageRegistry

Every string a customer sees on Facebook Messenger goes through `MessageRegistry`. No inline Bangla strings in Python files.

### 3.1 Add a new message
1. Open `backend/config/bot_messages.json`.
2. Find the right top-level category (`cart`, `order`, `product`, `header`, `hint`, `form`, `gate`, `error`, `system`, `catalog`, `greeting`, `identity`, `complaint`, `attachment`, `business_info`, `business_info_llm`). If nothing fits, add a new category — sparingly.
3. Add your key with a template string. Use named placeholders:
   ```json
   {
     "cart": {
       "already_in_cart_short": "এই পণ্যটি ইতিমধ্যে আপনার কার্টে আছে (×{qty})। 🛒{hint}"
     }
   }
   ```
4. Grep before adding — a semantically identical message probably already exists (`header.found_yes` is reused 4+ places).

### 3.2 Use the message
```python
from app.modules.bot.messages import msg

reply = msg.get("cart.empty_generic")                          # static
reply = msg.get("order.confirmed_received", order_code=code)   # interpolated
reply = msg.get("form.invalid_phone",
                fields="Phone, Payer Phone",
                template=msg.get("form.template_body"))         # nested template
```

### 3.3 What NOT to externalize
Code-level formatting glue stays inline. Examples that should NOT go into JSON:
- `f"৳{format_currency(price)}"` — currency prefix inside a loop
- `f" × {qty} = ৳{subtotal}"` — line-item math format
- `f"- {p['product_name']} ({_price_line(p)})"` — list-item rendering

Rule of thumb: if it's a standalone sentence a customer might quote back at you, externalize it. If it's a small formatting fragment inside a `for` loop building a list, leave it inline.

---

## 4. Service module structure

### 4.1 The 500-line rule
When a service file (`app/modules/**/services/*.py`) crosses ~500 lines, split it into a subpackage. Long monolithic modules are unreadable and confuse the IDE.

### 4.2 Reference layout — `app/modules/bot/services/messenger/`
```
messenger/
├── __init__.py       # re-exports public API only
├── formatting.py     # pure formatters (no I/O, no DB)
├── send.py           # external I/O (Facebook Send API)
├── cart.py           # domain-data helpers (session cart CRUD)
├── replies.py        # reply body builders (assemble strings)
├── catalog.py        # business/catalog reads
├── gates.py          # subscription/LLM preflight
└── orchestrator.py   # the top-level entry point (process_messaging_event)
```

Principles:
- **`__init__.py` re-exports only the public API.** Grep external callers first to see what's actually imported from the module elsewhere; that's your public surface.
- **Each module contains one concern.** `send` does I/O. `formatting` is pure. `replies` assembles strings. `orchestrator` coordinates.
- **Watch for circular imports.** If `replies` imports from `cart`, don't put reply builders in `cart`. Move them to `replies`.
- **A split is a pure refactor.** Don't rename, don't reformat, don't add types, don't add tests. Move code, add imports. That's it.

### 4.3 When to NOT split
- Fewer than ~400 lines: leave it.
- File you're touching for an unrelated bugfix: leave the split for a separate PR.
- Utility file with 20 unrelated helpers: this is a smell — refactor the concerns, not the file size.

---

## 5. Code standards

### 5.1 Clean architecture
- Clean Architecture + Repository Pattern (see `backend/CLAUDE.md`).
- `ApiResponse` wrapper for all endpoints. No raw `dict` / `list` returns.
- Validation at system boundaries only. Don't validate impossible states in internal code.
- No feature flags or backwards-compat shims for code you can just change.

### 5.2 Comments
Default to no comments. Add a comment only when the *why* is non-obvious (a hidden constraint, workaround, or invariant). Don't narrate what the code does — well-named identifiers already do that.

### 5.3 Error handling
Don't add try/except for scenarios that can't happen. Trust internal code and framework guarantees.

---

## 6. Docker

**You (the developer) run Docker.** Assistants (Claude Code etc.) never run `docker compose up/down/restart/build`. They may:
- `docker ps` (read-only)
- `curl http://localhost:8000/docs` (health check)
- `docker logs <container>` (read-only)

See `CLAUDE.md` at the repo root for the full rule.

---

## 7. Adding a new thing — checklist

| I'm adding... | It goes... | Loaded via... |
|---|---|---|
| Bot reply string | `config/bot_messages.json` | `msg.get("cat.key")` |
| Config JSON (packages, limits) | `config/<name>.json` | `Path(...) / "config" / "<name>.json"` |
| Service module (< 500 lines) | `app/modules/<domain>/services/<name>.py` | standard import |
| Service module (> 500 lines) | `app/modules/<domain>/services/<name>/` subpackage | re-export via `__init__.py` |
| Repository | `app/modules/<domain>/repositories/<name>_repo.py` | standard import |
| Router | `app/modules/<domain>/routers/<name>.py` | wired in `app/main.py` |
| Doc / plan | `docs/plan/*.md`, `docs/architecture/*.md`, etc. | N/A |
| HTML report | `docs/reports/*.html` — MUST be default dark-theme | N/A |

---

## 8. Bot search pipeline (query understanding + cascade)

Two coordinated pieces do the customer-message → product-list work.

### 8.1 Query analyzer — `app/modules/bot/services/query_analyzer.py`

Single structured-JSON LLM call. Runs BEFORE the follow-up matcher + intent
classifier. Skip conditions in `_should_analyze`: no session, no prior context,
or ≥8 tokens (long messages are self-contained enough for the existing pipeline).

Output schema:
```json
{
  "action": "search" | "reply" | "order_status_prompt",
  "query":  "<english search text>",
  "attributes": {
    "taste":     ["spicy", "sweet", ...],
    "dietary":   ["vegan", "gluten-free", ...],
    "cuisine":   ["asian", "bengali", ...],
    "meal":      ["snack", "breakfast", ...],
    "spice_min": int | null,  "spice_max": int | null,
    "sweet_min": int | null,  "sweet_max": int | null
  },
  "min_price": float | null,
  "max_price": float | null,
  "confidence": "high" | "low"
}
```

**Rules:**
- **Only `greeting` short-circuits with a canned reply.** All other intents
  fall through to the cascade — including `small_talk` and `unrelated`. LLMs
  mislabel legit product queries; dismissing a real customer is a worse UX
  than an extra intent-classifier LLM call.
- Attribute values MUST come from the fixed vocabularies in the analyzer's
  system prompt. New values are meaningless — no downstream code knows them.
- Confidence `low` → passthrough with raw text.
- Any LLM/JSON error → passthrough with raw text. The analyzer never breaks
  the reply.

### 8.2 Search cascade — `app/modules/catalog/services/search/cascade.py`

Order:
1. **Layer 1 EXACT** — exact `product_name` match.
2. **Layer 1.2 ATTRIBUTE FILTER** — JSONB filter on `enriched_metadata.attributes`.
   Only runs when the analyzer supplied non-empty `attributes`. This is what
   turns `"do you have anything spicy"` into hits across Sriracha / Kimchi /
   Chili Sauce, not just products literally named "Spicy X".
3. **Layer 1.5 KEYWORD CONTAINS** — ILIKE on `product_name` + `category` +
   `semantic_text` (which now includes flattened attribute descriptors, so
   "spicy" also hits via keyword).
4. **Layer 2 FUZZY (pg_trgm)** — typo-tolerant word_similarity.
5. **Layer 2.5 FULLTEXT** — ts_vector on semantic_text.
6. **Layer 2.7 TYPE SYNONYM** — GIN overlap on `product_type_synonyms`.
7. **Layer 3 ADAPTIVE VECTOR** — multi-vector semantic search on
   `vec_identity` / `vec_semantic` / `vec_full`.
8. Catalog / category fallbacks.

Budget-active or attribute-active queries force `tier=choose` when ≥2
candidates match — collapsing to `tier=found` hides options the customer
explicitly asked to compare.

### 8.3 Multi-vertical product understanding

The platform is a SaaS for ANY product type — grocery, electronics, medicine,
clothing, adult products, etc. A single page can hold multiple business_types
(see `BusinessProfile.business_types`). Attribute vocabularies are per-vertical,
loaded from a JSON schema registry, and NEVER hardcoded in Python.

#### Where the vocabularies live
- **Single source of truth:** `backend/config/product_attribute_schemas.json`.
  One top-level key per business_type. Each key holds an object of
  `attribute_name → {type, vocab}`.
- **Loader:** `app/modules/catalog/services/attribute_schemas.py` exposes a
  `schemas` singleton (mirrors the `msg` MessageRegistry pattern).
- **Attribute types:**
  | type | SQL operator | Client sends |
  |---|---|---|
  | `array_any` | JSONB `?|` | list of strings |
  | `array_all` | JSONB `?&` | list of strings (all must match) |
  | `exact`     | `->> = ` string equality | single string |
  | `range_int` | integer comparison on `->>` cast | `_min` and/or `_max` int |
  | `bool`      | `->> = 'true' / 'false'` | boolean |

#### How the vocabularies get used
1. **Enrichment (`product_upload_enrichment._normalize`)** — reads the page's
   `business_types`, injects each vertical's schema into the LLM prompt, asks
   the LLM to (a) pick the single best-fit vertical for THIS product (stored
   as `Product.resolved_vertical`) and (b) fill `enriched_metadata.attributes`
   using ONLY that vertical's keys and vocab.
2. **Query analyzer (`query_analyzer.analyze`)** — reads the page's
   `business_types`, injects the UNION of their schemas into the LLM prompt,
   asks the LLM to output `vertical_hint` + `attributes` from the right vocab.
3. **Search cascade (`product_search_repo.find_by_attributes`)** — reads the
   schema for `vertical_hint`, picks the SQL operator per key based on `type`,
   applies filters. Soft-boosts same-vertical products via
   `ORDER BY (resolved_vertical = vertical_hint) DESC`.

#### Adding a new business_type

Four edits, one branch:
1. `backend/app/modules/pages/services/business_types.py` — add a new dict to
   `BUSINESS_TYPES` with `key`, `label_en`, `label_bn`, `emoji`.
2. `backend/config/product_attribute_schemas.json` — add a schema entry under
   the new key. Follow existing patterns; keep vocabularies lowercase +
   hyphenated (no spaces).
3. (optional) `_SENSITIVE_SAFETY_RULES` in `product_upload_enrichment.py` AND
   `_SENSITIVE_ANALYZER_RULES` in `query_analyzer.py` — add a safety-note
   entry if the vertical requires special handling (medical, legal, adult).
4. Also list the key in `_meta.sensitive_verticals` in the JSON registry so
   the loader marks it correctly.

Every schema key MUST have a matching entry in `BUSINESS_TYPES` (parity is
verified by the loader). No code needs to change to add a new vertical — the
enrichment/analyzer/filter engines are all schema-driven.

#### Adding a new attribute to an existing vertical

One edit: add the attribute to the vertical's schema in
`backend/config/product_attribute_schemas.json`. Redeploy. Enrichment picks
it up on the next product upload, analyzer extracts it on the next customer
query, the filter engine applies the right SQL operator based on `type`.

No Python code change required.

#### `general_mixed` and open vocabularies

The `general_mixed` schema uses empty `vocab: []` arrays — the LLM emits
open-ended tokens. Less deterministic than fixed enums but useful for pages
that sell truly diverse catalogs. Cascade still works; keyword + vector
layers pick up the slack.

#### Sensitive verticals

`health_medicine` and `adult_products` are flagged in
`_meta.sensitive_verticals`. Both enrichment and analyzer inject extra safety
rules into the LLM prompt (no medical advice, no explicit language, etc.).
The same code path handles them — the difference is prompt content, not
control flow.

#### Cross-vertical queries (mixed stores)

When a page sells `[grocery, electronics]` and the customer asks something
ambiguous, the analyzer's `vertical_hint` may be `null`. In that case:
- Cascade still runs. No hard vertical filter.
- Attribute filter walks all known schemas looking up each key.
- Sorting falls back to `sold_count DESC` (no vertical boost).

Result: mixed stores work; queries that clearly belong to one vertical get
same-vertical results ranked first.

---

## 9. When conventions evolve

If you introduce a new pattern (a new config JSON, a new subpackage layout, a new naming rule), update this file in the same commit. This file is the single source of truth for "where does X go?" — a rule not written here doesn't exist for the next developer.
