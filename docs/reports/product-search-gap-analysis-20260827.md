# Product Search — Gap Analysis & Implementation Plan

**Date:** 2026-08-27
**Scope:** Compare the reference advanced RAG pipeline (steps 1-12) against our current CueBeeTest search system, identify every missing piece that causes search failures, and produce a concrete implementation plan.

---

## Part 1 — Reference System: What the Advanced Pipeline Does

The reference system is a full RAG pipeline with 11 ordered steps. The parts that affect product search are:

```
Customer Query
      │
      ▼
[Step 3] QueryPreprocessor
      • Detect language (Bengali, English, Japanese ...)
      • Translate query to ALL catalog languages
      • final_query = original + (Translation: ...)
      │
      ▼
[Step 4] HistoryLoader
      • Load last N conversation turns from Redis / Elasticsearch
      • LLM call (gpt-mini): rewrite ambiguous query using history
        "ওটার বড় সাইজ আছে?" + history("Arong Milk") → "Arong Full Cream Milk 1L আছে?"
      • Resolves pronouns, ordinals, implicit references
      • Calculates token budget for retrieval
      │
      ▼
[Step 5] EmbeddingStep
      • Conditional: only embeds if search_mode = CONTEXT or HYBRID
      • text-embedding-3-small → 1536-dim query_embedding
      │
      ▼
[Step 8] RetrievalStep — THREE strategies available:
      │
      ├─ FULL_TEXT  → ElasticsearchRetriever (BM25 keyword)
      │    • Extract keywords (language-specific NLP)
      │    • Two-pass: strict (min_should_match=1) then backfill (min_should_match=0)
      │    • Preference boosting: preferred field = +10 score bonus
      │
      ├─ CONTEXT   → QdrantRetriever (pure vector)
      │    • Build boost_filters from numbers + keywords + preferences
      │    • Two-pass: boosted vector search, then pure semantic fallback
      │    • Preference filtering: wrong-country docs excluded
      │
      └─ HYBRID    → Both in PARALLEL (2 threads)
           • ES keyword_results + Qdrant similarity_results simultaneously
      │
      ▼
[Step 9] RankingStep
      • FULL_TEXT / CONTEXT → PassthroughRanker (preserve original score order)
      • HYBRID              → RRFRanker: merge ES + Qdrant with Reciprocal Rank Fusion
          RRF score = 1/(k+rank_ES) + 1/(k+rank_Qdrant)   k=60
          → surface docs that score well in BOTH systems
      │
      ▼
[Step 10] ContextBuilder
      • Token-budget-aware section selection
      • Keyword synonym lookup from dictionary DB
      • Assemble final LLM prompt
      │
      ▼
[Step 11] GenerationStep → LLM response
```

---

## Part 2 — Our Current System: What We Have

```
Customer Message (Messenger)
      │
      ▼
Webhook → Redis dedup → ARQ queue
      │
      ▼
messenger.py — process_messaging_event
      │
      ├─ Subscription gate check
      ├─ Attachment redirect (no LLM)
      ├─ URL post-link match (no intent classification)
      └─ Plain text → Intent Classification Cascade (intent.py)
              │
              ├─ Stage -1: SeedPhrase pg_trgm fuzzy
              ├─ Stage 0:  IntentCache exact match
              ├─ Stage 1:  Embedding similarity ≥ 0.85
              ├─ Stage 1.5: UnrecognizedQuery early exit
              ├─ Stage 1.5b: Deterministic product probe (runs cascade layers 1-2.7)
              └─ Stage 2:  gpt-4o full LLM classify
      │
      ▼  (intent = product_search)
Product Search Cascade (search/cascade.py) — SEQUENTIAL
      │
      ├─ Layer 1:   find_exact     — exact case-insensitive name match
      ├─ Layer 1.5: find_keyword_contains — content-word ILIKE scan
      ├─ Layer 2:   find_fuzzy     — pg_trgm SIMILARITY ≥ 0.35
      ├─ Layer 2.5: find_fulltext  — ts_vector full-text
      ├─ Layer 2.7: find_by_type_synonyms — GIN array (vague queries only)
      └─ Layer 3:   multi_vector_search — pgvector cosine on 3 vectors
              Each layer: if hit → STOP. Vector only runs when all above miss.
      │
      ▼
Tier: found / choose / similar / none → Bangla reply → Meta Send API
```

---

## Part 3 — The Two Core Failure Cases

### Failure Case A — Product EXISTS but user describes use-case, not name

**Scenario:**
> Product in DB: `"Arong Full Cream Milk"` with `semantic_text = "nutritious breakfast dairy drink 500ml"`
> Customer asks: `"সকালের নাস্তায় শিশুর জন্য পুষ্টিকর কিছু আছে?"` ("anything nutritious for a child's breakfast?")

**What happens in our system:**
| Layer | Query vs Product | Result |
|-------|-----------------|--------|
| Layer 1 exact | `"সকালের নাস্তায় শিশুর..."` ≠ `"arong full cream milk"` | miss |
| Layer 1.5 keyword | content words: `['সকালের','নাস্তায়','শিশুর','পুষ্টিকর']` — none appear in product_name | miss |
| Layer 2 fuzzy | trigram similarity of Bangla sentence vs English product name | miss |
| Layer 2.5 fulltext | ts_vector for Bangla text vs English semantic_text | miss |
| Layer 2.7 synonyms | query nouns don't overlap type_synonyms (only runs for ≤2 words) | not run |
| Layer 3 vector | embeds Bangla query → cosine vs `vec_semantic` → combined_score = 0.67 → **similar** | hit |

**But then:**
- Type gate: query nouns = `['সকালের','শিশুর','পুষ্টিকর']`, product synonyms = `['milk','dairy','full cream']`
- **Zero overlap → tier = "none"** → bot replies "দুঃখিত, পাওয়া যাচ্ছে না"
- **WRONG.** Product exists, search found it, but type gate killed it.

---

### Failure Case B — User asks for product by name but script/spelling differs

**Scenario:**
> Product in DB: `product_name = "Arong Full Cream Milk"` (stored in English)
> Customer asks: `"আরং মিল্ক আছে?"` (written in Bangla script)

**What happens:**
| Layer | Result | Why |
|-------|--------|-----|
| Layer 1 exact | miss | `"আরং মিল্ক"` ≠ `"arong full cream milk"` |
| Layer 1.5 keyword | miss | `['আরং','মিল্ক']` — Bangla script, ILIKE misses English product_name |
| Layer 2 fuzzy | miss | pg_trgm on cross-script strings scores near 0 — different Unicode blocks |
| Layer 2.5 fulltext | miss | ts_vector tokenizes differently across scripts |
| Layer 2.7 synonyms | partial | only if 'milk' is in type_synonyms AND query ≤2 words |
| Layer 3 vector | **hit at 0.70** | semantic similarity works across scripts via embeddings |

**Result:** Goes all the way to Layer 3, pays for an embedding call that could have been avoided, and ONLY works if the product has a strong `vec_identity` score. If the page owner uploaded the product name in English but customers search in Bangla — EVERY single search for that product goes to Layer 3.

---

### Failure Case C — Follow-up with implicit reference (pronoun)

**Scenario:**
> Turn 1: Bot showed "Arong Full Cream Milk — ৯৫ টাকা"
> Turn 2: Customer asks: `"এটার ছোট সাইজ আছে?"` ("does this have a small size?")

**What happens:**
- `try_resolve_followup` checks if text matches `CHEAP_WORDS / EXPENSIVE_WORDS / ordinal patterns`
- `"এটার ছোট সাইজ"` matches none of those patterns
- Falls through to full intent classification cascade
- gpt-4o classifies as `product_search` with `normalized_query = "ছোট সাইজ"`
- Search for `"ছোট সাইজ"` across all product layers → no match
- **tier = "none"** — bot says product doesn't exist
- **WRONG.** Customer was asking about the product already shown.

---

## Part 4 — Full Gap Table: Reference System vs Our System

| Capability | Reference System | Our System | Impact |
|-----------|-----------------|-----------|--------|
| **Language detection** | Yes — auto-detects en/bn/ja | No | Cross-script search fails |
| **Query transliteration** | Yes — translates to all dataset languages | No | Bangla query ≠ English product name |
| **Pronoun / reference resolution** | Yes — LLM rewrites "ওটা" → actual product name | Only ordinals + cheap/expensive keywords | Follow-up queries fail |
| **Query expansion at search time** | Yes — synonyms from dictionary DB for every layer | Only at Layer 3 (query_expansion_cached) | Layers 1-2.7 search raw text |
| **Keyword-only search engine** | Elasticsearch BM25 with backfill pass | pg_trgm + fulltext in Postgres | No backfill within a layer |
| **Vector search engine** | Qdrant — two-pass (boosted + pure semantic) | pgvector — single pass | Weaker semantic recall |
| **Hybrid search** | ES + Qdrant in PARALLEL | Sequential: keyword layers then vector (last resort) | Good keyword match masks better semantic match |
| **Ranking / score merging** | RRF (Reciprocal Rank Fusion) merges both sources | Winner-takes-all per layer, no score merging | Cross-layer scoring impossible |
| **Search mode routing** | FULL_TEXT / CONTEXT / HYBRID per query type | Always full 6-layer cascade | Over-engineered for simple queries, under-powered for semantic ones |
| **Type gate** | None — relevance via combined score only | Hard gate: zero synonym overlap = tier=none | Over-rejects valid semantic matches |
| **Preference boosting** | +10 boost score for preferred field values | No preference scoring in search | No personalization signals used |
| **Multi-turn context** | Full conversation history + LLM condense | Last search results only (JSONB, no history) | Cannot resolve references to earlier turns |
| **Product semantic_text quality** | N/A (different domain) | Depends on LLM enrichment prompt quality | If semantic_text missing Bangla query terms → vector miss |
| **Intent cache for product queries** | All queries embeddable and cacheable | Product_search explicitly never cached | Same query costs LLM every time |
| **Backfill search** | Yes — ES two-pass (strict then relaxed) | No — layer either hits or passes through | Relevant docs with partial keyword match missed |

---

## Part 5 — Root Causes, Ranked by Severity

### P0 — System broken (product exists, returns "not found")

**P0-A: Type gate over-rejection**
- File: `backend/app/modules/catalog/services/search/cascade.py`
- The type gate (`if top_hit's synonyms don't overlap query nouns → tier=none`) is a hard filter
- It runs AFTER the vector search finds a match, then discards it
- Use-case queries ("পুষ্টিকর নাস্তা") will never share tokens with product_type_synonyms (["milk","dairy"])
- **Fix:** Convert hard gate to score penalty. Subtract from combined_score instead of returning none.

**P0-B: Cross-script search failure (Bangla query ↔ English product name)**
- No transliteration or canonical form in search
- Layers 1-2.7 are all text-match based and fail across Unicode scripts
- The entire burden falls on Layer 3 vector search
- **Fix:** At enrichment time, store a `name_normalized` column (English + Bangla phonetic form). At search time, normalize the query to the same canonical form and search Layer 1 against `name_normalized`.

**P0-C: Sequential cascade stops too early**
- If Layer 1.5 finds a partial keyword match (e.g. "breakfast" in product_name), it returns IMMEDIATELY
- Vector search never runs, so a more relevant semantic match is never considered
- Example: query "protein-rich breakfast" → Layer 1.5 returns "Breakfast Pack" (score 1.0) → stops → never finds "Horlicks" (would score 0.85 semantic)
- **Fix:** Always run keyword layers AND vector layer in parallel for product_search, then merge with RRF.

---

### P1 — Severely degrades search quality

**P1-A: No LLM query rewriting for pronoun resolution**
- `try_resolve_followup` only matches hardcoded keyword sets (cheap, expensive, first, second, এটা in ordinal context)
- All other conversational references ("এটার দাম", "ওইটা নিব", "আগের পণ্য") fall through to full cascade
- The cascade gets a meaningless fragment instead of the resolved product name
- **Fix:** Implement `QueryRewriter` service. After `try_resolve_followup` fails, call gpt-mini with last 3 turns + current query to rewrite to a standalone product search query.

**P1-B: Query-side expansion only at Layer 3**
- `query_expansion.expand_query_cached(query)` is only called at Layer 3
- Layers 1-2.7 search raw customer text against product fields
- A customer asking "দুগ্ধজাত পণ্য" (dairy products) will miss at Layers 1-2.7 even though products have "dairy" in semantic_text
- **Fix:** Run `expand_query` before the cascade starts and use expanded terms in all keyword layers.

**P1-C: semantic_text quality gap**
- Products enriched via gpt-4o, but the prompt may not explicitly ask for:
  - Common Bangla query terms users would actually type
  - Use-case descriptions ("শিশুর খাবার", "সকালের নাস্তা")
  - Category synonyms in both scripts
- If semantic_text is in English only, Bangla semantic queries score lower
- **Fix:** Update enrichment prompt to explicitly generate Bangla use-case descriptions and common search terms as part of `semantic_text`.

---

### P2 — Cost and performance issues

**P2-A: No caching of product search results**
- Every product_search intent hits the full cascade
- 100 customers asking "আরং মিল্ক আছে?" = 100 cascade runs (possibly 100 embedding calls if they all reach Layer 3)
- **Fix:** Cache product search results per `(page_id, normalized_query)` in Redis with TTL=10 min. Invalidate on product approval/rejection.

**P2-B: No backfill within keyword layers**
- Layer 2 (fuzzy) uses `SIMILARITY ≥ 0.35` — documents below threshold are completely dropped
- No relaxed fallback to surface near-matches
- **Fix:** Add a backfill pass inside `find_fuzzy`: if results < 3, re-run with `SIMILARITY ≥ 0.20` and mark as "low confidence".

**P2-C: Always embedding at Layer 3 even for simple queries**
- A query like "Arong Milk" should hit Layer 1 and stop
- But if the product is stored in Bangla script, it falls all the way to Layer 3
- Each Layer 3 call = 1 embedding API call ($0.00002) + latency
- **Fix:** Resolved by P0-B (cross-script normalization). Once Layer 1 catches the canonical form, embedding is not needed.

---

## Part 5.5 — Ground-Truth Corrections (from codebase audit, 2026-08-27)

Before finalizing the plan, a full audit of `cascade.py`, `product_search_repo.py`, `product_upload_enrichment.py`, `intent.py`, `messenger.py`, `models.py`, `openai_client.py`, `query_expansion.py`, `subscription_cache.py`, and `core/cache.py` was performed. The audit uncovered facts that change several design choices:

**Silent enrichment bug (P0 by itself)** — `product_upload_enrichment.py:80-85` builds `semantic_text` using `enriched_metadata.get('synonyms_en', [])`, but the LLM prompt at lines 148-171 asks for `synonyms_english` (and `synonyms_bangla`, `synonyms_banglish`). The key never matches — **every existing product's `semantic_text` is missing all enriched synonyms, and so is every `vec_semantic` embedding built from it.** Fixing this one-line bug likely lifts semantic recall by 20-40% before any other change ships.

**Existing infrastructure the earlier plan didn't leverage:**
- `products.enriched_metadata` is already `JSONB` with `default=dict`. `name_bn`, `bangla_search_terms`, `banglish_search_terms`, `use_case_bn` all belong here — **no new column, no DB reset.**
- `product_type_synonyms` already stores English + Bengali script + Banglish (`["black tea","tea","কালো চা","চা","keemun","kalo cha"]`). Layer 2.7 (GIN array overlap) already works cross-script when the customer's exact term is in the array.
- Query expansion is already cached in-process (`OrderedDict`, 2000 entries, 24h TTL). No Redis needed for that.
- Three HNSW indexes on `vec_identity`, `vec_semantic`, `vec_full` exist (`m=16, ef_construction=64`). No re-indexing needed.
- Costs are logged via `log_cost(db, page_id=, operation=, model=, tokens_input=, tokens_output=, cost_usd=, cost_bdt=)` in `app/shared/cost_logger.py`. Every LLM call in the new plan must call this.
- LLM calls follow the pattern in `intent.py:339-346`: `call_openai(lambda: get_client_with_timeout().chat.completions.create(...), critical=True)`. Handles the 2s timeout + circuit breaker automatically. Query rewriter uses the same pattern.

**Corrected tier thresholds** (from `cascade.py:136-160`):
- `found`: `combined_score >= 0.70` AND single clear winner
- `choose`: `combined_score >= 0.65` AND ≥2 hits within `CLOSE_SCORE_MARGIN = 0.10` of top
- `similar`: `combined_score < 0.70` but above `MIN_MATCH_SCORE = 0.38`
- `none`: below 0.38 OR type-gate hard-rejected

**Corrected multi-vector formula** (from `adaptive/search.py:12-16`):
`combined_score = 0.30·score_identity + 0.50·score_semantic + 0.15·score_full + 0.05·score_keyword`
(the plan should not change these weights without benchmark data)

**Corrected LLM model in classify path**: Stage 2 uses `gpt-4o`, not `gpt-4o-mini` (see `intent.py:340`). Enrichment uses `gpt-4o-mini` at temperature 0.3.

**`try_resolve_followup` reality** (`intent.py:496-536`): pure deterministic word-set match against 4 sets — `FOLLOWUP_CHEAP_WORDS`, `FOLLOWUP_EXPENSIVE_WORDS`, `FOLLOWUP_ORDINAL_WORDS`, `FOLLOWUP_REFERENCE_WORDS`. Anything else falls through to classify. This is why "এটার ছোট সাইজ" fails: `এটা` matches REFERENCE_WORDS and picks products[0], but the "ছোট সাইজ" (small size) constraint is discarded.

**Conversation history reality** (`models.py:343-368`): `ConversationSession` stores `last_search_results` (JSONB list of products shown) and `last_intent` — but **no multi-turn text buffer**. The query rewriter needs a new JSONB column `recent_turns` (see B1 below).

**Messenger insertion point** (`messenger.py:703-716`): `try_resolve_followup` is called at line 707. The query rewriter must run **before** line 707 so followup benefits from the resolved text.

---

## Part 6 — Implementation Plan

> **Fixed system constraints (locked — do not change):**
> - Products are **always uploaded in English** — single-product form or CSV. The catalog never contains Bangla-script product names.
> - End customers ask in exactly **three languages: English, Bangla (native script), and Banglish (romanized Bangla)**.
> - The system **always responds in Bangla**, regardless of the customer's input language.
>
> These constraints shape every implementation decision below. B1's query rewriter must always produce an English output to match the English catalog. B3's enrichment prompt must explicitly cover all three input languages. Cross-script fields live in `enriched_metadata` JSONB — no new column and **no DB reset needed** (a genuine change vs. the earlier draft).

### Sprint 0 — Quick Wins (Day 1, no DB reset, high leverage)

These land before anything else because they are cheap, reversible, and unlock big recall gains without touching architecture.

#### Q1: Fix the `synonyms_en` key mismatch bug (30 minutes)

**File:** `app/modules/catalog/services/product_upload_enrichment.py:80-85`

**Current (broken):**
```python
semantic_text = (
    f"{' '.join(type_synonyms)} "
    f"{product.description or ''}. "
    f"Synonyms: {', '.join(enriched_metadata.get('synonyms_en', []))}. "   # WRONG key
    f"Use cases: {', '.join(enriched_metadata.get('use_cases', []))}"
)
```
LLM returns `synonyms_english`, `synonyms_bangla`, `synonyms_banglish` (see prompt at line 156-159). The `synonyms_en` lookup silently returns `[]` for every product.

**Fix:**
```python
english_syns  = enriched_metadata.get("synonyms_english", []) or enriched_metadata.get("synonyms_en", [])
bangla_syns   = enriched_metadata.get("synonyms_bangla", [])
banglish_syns = enriched_metadata.get("synonyms_banglish", [])
use_cases     = enriched_metadata.get("use_cases", [])

semantic_text = (
    f"{' '.join(type_synonyms)} "
    f"{product.description or ''}. "
    f"Synonyms: {', '.join(english_syns + bangla_syns + banglish_syns)}. "
    f"Use cases: {', '.join(use_cases)}"
)
```

**Migration:** Existing products already have the correct keys inside `enriched_metadata`. All that's needed is to regenerate `semantic_text` and `vec_semantic` for every existing product. Reuse the existing admin batch reprocess path in `app/modules/catalog/services/search/adaptive/admin_service.py` — no new tooling required.

**Cost:** 3 embeddings per product × (products in `live` state). At $0.02 / 1M tokens, a 10 000-product catalog costs ~$0.05 total.

---

#### Q2: Feature flags for every subsequent fix (30 minutes)

Every new switch below is gated by an env-var read from `os.getenv(...)`. This keeps rollback to a single restart and matches how the codebase already ships behavior toggles.

Add to `app/core/settings.py` (or wherever env-reads live — check the actual location):
```python
SEARCH_HYBRID_ENABLED         = os.getenv("SEARCH_HYBRID_ENABLED", "false").lower() == "true"
SEARCH_TYPE_GATE_MODE         = os.getenv("SEARCH_TYPE_GATE_MODE", "hard")  # hard | penalty
QUERY_REWRITER_ENABLED        = os.getenv("QUERY_REWRITER_ENABLED", "false").lower() == "true"
SEARCH_FUZZY_BACKFILL_ENABLED = os.getenv("SEARCH_FUZZY_BACKFILL_ENABLED", "false").lower() == "true"
SEARCH_RESULT_CACHE_ENABLED   = os.getenv("SEARCH_RESULT_CACHE_ENABLED", "false").lower() == "true"
SEARCH_PRE_EXPAND_ENABLED     = os.getenv("SEARCH_PRE_EXPAND_ENABLED", "false").lower() == "true"
```

All default to `false`. Flip to `true` in `.env` **only after** the corresponding fix ships and is smoke-tested. Never edit `.env` directly per project rule — the user sets flags manually.

---

#### Q3: Search-decision metrics via existing `CostLog.extra` (2 hours)

**File:** `app/modules/catalog/services/search/cascade.py` (at the end of `search_products`, before return)

We already have `CostLog` with a JSONB `extra` field (`models.py:230`). Emit one row per resolved search — no new table, no new dependencies:

```python
from app.shared.cost_logger import log_cost

log_cost(
    db=db,
    page_id=page_id,
    operation="product_search_decision",
    cost_usd=0, cost_bdt=0,             # decision log — no dollar cost
    extra={
        "tier": result["tier"],          # found | choose | similar | none
        "match_layer": result.get("match_layer"),
        "query_length": len(query.split()),
        "query_has_bangla": _has_bangla_script(query),
        "rewriter_fired": bool(context.get("rewriter_fired")),
        "type_gate_penalized": bool(context.get("type_gate_penalized")),
        "top_score": result.get("top_score"),
    },
    commit=False,   # piggyback on the outer session's commit
)
```

This lets you answer real questions after rollout: "how often does the type gate fire?", "what fraction of Bangla queries hit Layer 1 with the new `name_bn` path?", "how often does the rewriter change the outcome?" — all queryable with a single `SELECT ... FROM cost_logs WHERE operation = 'product_search_decision'`.

---

### Sprint A — P0 Fixes (implement first, unblocks correct results)

#### A1: Type Gate — penalty mode + long-query bypass (1 day)

**Current behavior** (`cascade.py:261-276`, verified in audit):
```python
# Fires on Layer 3 results only. Bypassed when top_syns is empty (legacy tolerance).
query_nouns = _extract_query_nouns(query)   # includes single words + bigrams
top_syns    = set(top.product_type_synonyms or [])
if query_nouns and top_syns and not any(n in top_syns for n in query_nouns):
    return {"tier": "none", "results": []}
```

**Why it over-rejects:** use-case queries (`"সকালের নাস্তায় শিশুর জন্য পুষ্টিকর কিছু"`) contain zero `type_synonyms` overlap by design — they describe *situations*, not the product identity. The Layer 3 vector already scored 0.67, but the gate discards it.

**New behavior — three-way gate governed by `SEARCH_TYPE_GATE_MODE`:**

```python
from app.core.settings import SEARCH_TYPE_GATE_MODE

SYNONYM_GATE_PENALTY   = 0.15   # keep conservative — 0.25 was too harsh vs. our 0.65 tier line
USE_CASE_QUERY_TOKENS  = 5      # queries this long are treated as use-case / descriptive

query_nouns = _extract_query_nouns(query)
top_syns    = set(top.product_type_synonyms or [])
has_overlap = bool(query_nouns and top_syns and any(n in top_syns for n in query_nouns))

if has_overlap or not top_syns:
    pass  # legacy tolerance preserved
elif SEARCH_TYPE_GATE_MODE == "hard":
    return {"tier": "none", "results": []}      # unchanged behavior when flag off
else:  # "penalty"
    # Long/descriptive query → do not penalize at all (it's a use-case query, gate doesn't apply)
    if len(query.split()) > USE_CASE_QUERY_TOKENS:
        context["type_gate_penalized"] = False
    else:
        top.combined_score -= SYNONYM_GATE_PENALTY
        context["type_gate_penalized"] = True
    # Re-run tier decision on adjusted score — do NOT force tier="none"
```

**Why 0.15, not 0.25:** current tier boundaries are 0.70 (found) and 0.65 (choose). A 0.25 penalty flips a real 0.72 match to 0.47 = `similar` at best. 0.15 keeps a 0.72 → 0.57 (similar, still surfaces) and correctly kills a 0.68 → 0.53 weak match. Tune with the Q3 metrics after 1 week.

**Rollout:** ship with `SEARCH_TYPE_GATE_MODE=hard` (no behavior change). After 3-7 days of metrics collection under `hard`, flip to `penalty` and compare tier distributions. Rollback is one env var.

**Tables affected:** None — logic change only in `cascade.py`.

---

#### A2: Cross-Script Matching via `enriched_metadata` JSONB (1.5 days, NO DB reset)

**Design change from earlier draft:** the audit confirmed `products.enriched_metadata` is already `JSONB` with `default=dict`. Cross-script data lives here as JSONB keys — no new column, no schema migration, no reset. Existing rows keep working; new keys populate on next enrichment.

**Step 1 — Enrichment prompt extension** (`product_upload_enrichment.py:148-171`)

Extend the JSON schema the LLM emits (see B3 below for the full new prompt). The new keys land in `enriched_metadata`:
```json
{
  "name_bn":            "আরং ফুল ক্রিম মিল্ক",          // Bangla-script transliteration of product_name
  "name_banglish":      "arong full cream milk",         // canonical Banglish (lowercased, no diacritics)
  "bangla_search_terms":  ["শিশুর দুধ", "সকালের নাস্তা", ...],
  "banglish_search_terms":["shishur dudh", "sokaler nasta", ...],
  "use_case_bn":        "সকালের নাস্তায় বা শিশুর জন্য পুষ্টিকর দুধ..."
}
```
Everything else stays as-is (`product_type_synonyms`, `synonyms_english/bangla/banglish`, `use_cases`, `keywords`, `material`, `season`).

**Step 2 — Functional indexes for Layer 1 exact-match on Bangla / Banglish name**

Add to `app/bootstrap/postgres.py` (this file already creates HNSW/GIN indexes at startup — same pattern):
```sql
CREATE INDEX IF NOT EXISTS ix_products_name_bn_lower
ON products (LOWER(enriched_metadata->>'name_bn'))
WHERE enriched_metadata ? 'name_bn';

CREATE INDEX IF NOT EXISTS ix_products_name_banglish_lower
ON products (LOWER(enriched_metadata->>'name_banglish'))
WHERE enriched_metadata ? 'name_banglish';
```
Functional indexes on JSONB expressions — no DDL on `products` itself, safe to add at any time.

**Step 3 — Query script detection** (helper only, no new module needed — extend `app/modules/catalog/services/search/adaptive/normalizer.py` which already handles text normalization)

```python
# Detect script by Unicode range only. No LLM, no external lib.
_BENGALI_RANGE = range(0x0980, 0x09FF + 1)

def detect_script(text: str) -> str:
    bengali_chars = sum(1 for c in text if ord(c) in _BENGALI_RANGE)
    latin_chars   = sum(1 for c in text if c.isascii() and c.isalpha())
    if bengali_chars > 0 and bengali_chars >= latin_chars:
        return "bangla"        # native script (majority Bengali codepoints)
    return "english_or_banglish"  # ASCII letters — could be either

def normalize_query_variants(text: str) -> dict:
    """One-shot: return every form to try in the DB layer."""
    lowered = text.strip().lower()
    return {
        "raw": text,
        "en_form": lowered,      # for product_name / name_banglish comparison
        "bn_form": text.strip() if detect_script(text) == "bangla" else None,
    }
```

**Step 4 — Layer 1 exact-match update** (`product_search_repo.py:76-91`, `find_exact`)

```python
def find_exact(db, page_id, query, limit=5):
    variants = normalize_query_variants(query)
    stmt = text("""
        SELECT * FROM products
        WHERE page_id = :pid
          AND review_status = 'live'
          AND (
                 LOWER(product_name) = :en
              OR LOWER(enriched_metadata->>'name_banglish') = :en
              OR (:bn IS NOT NULL AND enriched_metadata->>'name_bn' = :bn)
          )
        LIMIT :lim
    """)
    return db.execute(stmt, {
        "pid": page_id, "en": variants["en_form"],
        "bn": variants["bn_form"], "lim": limit,
    }).all()
```

**Migration (no DB reset):** existing `live` products have `enriched_metadata` populated but without the new keys. Trigger the existing admin batch-reprocess flow (see `adaptive/admin_service.py`) after Q1 + B3 land. Reprocess re-runs the LLM enrichment, refills `enriched_metadata` with the new keys, and rebuilds `semantic_text` + all three vectors. New products just get it on first enrichment. Cost: ~$0.001 per product for the LLM + embeddings.

**Tables affected:** none. Two functional indexes added to `bootstrap/postgres.py`.

---

#### A3: Parallel Hybrid Search with RRF (3 days, gated by `SEARCH_HYBRID_ENABLED`)

**Design constraint:** the existing sequential cascade must keep working when the flag is off. New code lives in a new file; `cascade.py` grows a single branch at the top:

```python
# cascade.py: search_products() — new entry-branch
from app.core.settings import SEARCH_HYBRID_ENABLED

# 1) Fast path stays first — cheap and precise
exact = await find_exact(db, page_id, query, limit=limit)
if exact:
    return _resolve_tier(exact, query, match_layer="exact")   # returns immediately

# 2) Fork: legacy sequential vs. new hybrid
if SEARCH_HYBRID_ENABLED:
    return await hybrid_search.run(db, page_id, query, limit, category, min_price, max_price)
# else fall through to Layer 1.5 → 2 → 2.5 → 2.7 → 3 as today
```

**New flow when flag is on:**
```
search_products(query, page_id)
        │
        ├─ Layer 1 (find_exact) — English + name_bn + name_banglish
        │   → tier=found: return immediately
        │
        └─ HYBRID (parallel via asyncio.gather):
            ┌────────────────────────────┬─────────────────────────────┐
            │  Keyword Branch            │  Vector Branch              │
            │  (in-process, no LLM)      │  (1 embedding call)         │
            │                            │                             │
            │  Layer 1.5 keyword_contains│  embed_query(expanded_text) │
            │  Layer 2   pg_trgm fuzzy   │  multi_vector_search        │
            │  Layer 2.5 ts_vector       │  (combined 3-vector score)  │
            │  Layer 2.7 type_synonyms   │                             │
            │  → union, take top 5 by    │  → top 5 by combined_score  │
            │    per-layer score         │                             │
            └────────────────────────────┴─────────────────────────────┘
                                │
                                ▼
              RRF merge over TOP-5 from each branch, k=60:
              rrf_score(doc) = 1/(60 + rank_keyword) + 1/(60 + rank_vector)
              (docs present in only one branch keep the single 1/(60+rank) term)
                                │
                                ▼
              Type-gate (A1 policy) applied to top hit
                                │
                                ▼
              Tier decision using the SAME thresholds as today
              (found ≥ 0.70 collapse boundary calibrated against RRF distribution —
              see calibration note below)
```

**RRF score calibration note:** RRF scores are on a different scale than `combined_score`. Do NOT pass raw RRF into the existing `_resolve_multi_vector_hits` thresholds (0.70 / 0.65 / 0.38). Two options — pick one and lock:
1. **Rank-only tier decision** (simpler, recommended): tier=`found` iff top-1 has RRF rank 1 in *both* branches; tier=`choose` iff top-3 has ≥2 docs present in both branches; tier=`similar` otherwise. Ignore the raw score.
2. **Normalized RRF**: `normalized = rrf_score / theoretical_max_rrf` where `theoretical_max_rrf = 2/(60+1)`. Then reuse existing thresholds. Requires empirical retuning; not recommended without benchmark data.

Ship option 1 first. Move to option 2 only if metrics show tier misclassification.

**New file:** `app/modules/catalog/services/search/hybrid_search.py`
```python
import asyncio
from app.modules.catalog.repositories import product_search_repo
from app.modules.catalog.services.search.adaptive import search as adaptive_search
from app.modules.catalog.services.search.adaptive import query_expansion

RRF_K = 60

async def run(db, page_id, query, limit, category, min_price, max_price):
    expanded = query_expansion.expand_query_cached(query)   # already cached, 24h TTL

    keyword_task = asyncio.to_thread(_run_keyword_branch, db, page_id, expanded, category, min_price, max_price)
    vector_task  = asyncio.to_thread(_run_vector_branch,  db, page_id, expanded, category, min_price, max_price)
    keyword_hits, vector_hits = await asyncio.gather(keyword_task, vector_task)

    merged = _rrf_merge(keyword_hits, vector_hits, k=RRF_K, limit=limit)
    return _tier_from_rrf_ranks(merged, keyword_hits, vector_hits)
```

**Do NOT change:** `adaptive/search.py:multi_vector_search`, `product_search_repo.py`, any repo function. This is purely an orchestrator addition.

**Rollout:** ship with `SEARCH_HYBRID_ENABLED=false`. Flip in staging first, verify Q3 metrics show fewer `tier=none` on Bangla-script queries, then flip in prod.

---

### Sprint B — P1 Fixes (improves quality for semantic and conversational queries)

#### B1: LLM Query Rewriter (2.5 days, gated by `QUERY_REWRITER_ENABLED`)

**Constraint note:** Customer query can arrive in English, Bangla, or Banglish. The rewritten output must always be **in English** so it can match against the English-only catalog. The bot response stays Bangla — only the internal search query is English.

**Placement change from earlier draft** — the rewriter runs **before** `try_resolve_followup`, not after. Reason: followup is deterministic word-set matching against `{cheap/expensive/ordinal/reference}` sets (`intent.py:496-536`). When it matches `এটা` in `"এটার ছোট সাইজ"`, it grabs `products[0]` but drops the `"ছোট সাইজ"` constraint. If the rewriter first turns that into `"Arong Full Cream Milk small size"`, followup either matches with the constraint intact or falls through to a search that finds the small variant.

**Skip conditions (do NOT call LLM every message):** the rewriter is gated by cheap pre-checks so we only pay when it helps.
```python
def _should_rewrite(session, text: str) -> bool:
    if session is None or not session.last_search_results:
        return False    # no history to resolve against
    tokens = text.strip().split()
    if len(tokens) >= 8:
        return False    # long queries are self-contained
    text_l = text.lower()
    followup_signals = (
        _has_reference_word(text_l)      # এটা / ওটা / এই / this / that
        or _has_ordinal_word(text_l)     # প্রথম / দ্বিতীয় / first / second
        or _has_price_word(text_l)       # সস্তা / দামি / cheap / expensive
        or len(tokens) <= 3              # very short → probably a follow-up refinement
    )
    return followup_signals
```
The predicate covers ~80% of ambiguous follow-ups and skips the LLM on greetings/off-topic/order-code messages.

**Storage change to `ConversationSession`** — the model only stores `last_search_results` today (`models.py:358`). We need a small text turn history so the rewriter has context. Add one JSONB column:
```python
# models.py — Product change requires DB reset per project rule; ConversationSession does too.
# Bundle this with A2 in one reset cycle if there is one — otherwise reset just this table
# (CASCADE from conversation_sessions is limited to itself).
recent_turns = Column(JSONB, default=list)   # list of {"role","text","ts"}, capped at last 5
```
Update pattern in `messenger.py`, next to where `last_message_at` is bumped:
```python
turns = (session.recent_turns or [])[-4:]  # keep last 4, we append the new one → 5 total
turns.append({"role": "user", "text": text[:400], "ts": now.isoformat()})
session.recent_turns = turns
```
Do the same append with `role="bot"` after the reply is sent, capped identically. `[:400]` prevents JSONB bloat.

**Note on DB reset:** since A2 no longer requires a reset (JSONB extension), B1 IS the only schema addition in this plan. That means we still need one DB reset — but only one, and it's a much smaller change (single nullable column).

**New service:** `app/modules/bot/services/query_rewriter.py`

```python
"""LLM-backed query rewriter. Follows the intent.py:339-346 LLM-call pattern."""
import json
from app.integrations.openai_client import call_openai, get_client_with_timeout, CircuitOpenError
from app.shared.cost_logger import log_cost
from app.modules.catalog.services.cost_calculator import calculate_actual_costs

_SYSTEM_PROMPT = """You rewrite chat queries into a standalone English product search query.

Rules:
- Input query may be in English, Bangla (Bengali script), or Banglish (romanized Bangla).
- Output MUST be plain English suitable for searching a product catalog.
- Resolve pronouns (this, that, এটা, ওটা) and ordinals using the recent turns.
- Preserve size/quantity/color/price constraints from the new query.
- If the new query is unrelated to the recent turns, output the new query translated to English.
- Output ONLY the rewritten query. No JSON, no explanation, no quotes."""

async def rewrite_query(db, page_id, session, raw_query: str) -> tuple[str, bool]:
    """Return (english_query, rewriter_fired). Never raises — always returns something usable."""
    if not _should_rewrite(session, raw_query):
        return raw_query, False

    turns = session.recent_turns or []
    last_products = session.last_search_results or []
    user_msg = (
        f"Recent turns: {json.dumps(turns[-4:], ensure_ascii=False)}\n"
        f"Last products shown: {json.dumps([p['product_name'] for p in last_products[:5]], ensure_ascii=False)}\n"
        f"New query: {raw_query}"
    )

    try:
        response = call_openai(
            lambda: get_client_with_timeout().chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user",   "content": user_msg},
                ],
                temperature=0.1,
                max_tokens=60,
            ),
            critical=True,  # webhook hot path — bypass daily cost cap, respect circuit breaker
        )
    except CircuitOpenError:
        return raw_query, False  # breaker open → fall through, no rewrite

    rewritten = (response.choices[0].message.content or "").strip().strip('"').strip("'")
    if not rewritten:
        return raw_query, False

    # Cost logging — same pattern as intent.py and product_upload_enrichment.py
    usage = getattr(response, "usage", None)
    if usage is not None:
        cost_usd, cost_bdt = calculate_actual_costs(
            llm_input_tokens=getattr(usage, "prompt_tokens", 0),
            llm_output_tokens=getattr(usage, "completion_tokens", 0),
            embedding_tokens=0,
        )
        log_cost(
            db=db, page_id=page_id, operation="query_rewrite",
            model="gpt-4o-mini",
            tokens_input=getattr(usage, "prompt_tokens", 0),
            tokens_output=getattr(usage, "completion_tokens", 0),
            cost_usd=float(cost_usd), cost_bdt=float(cost_bdt),
            extra={"raw_query": raw_query[:200], "rewritten": rewritten[:200]},
            commit=False,
        )
    return rewritten, True
```

**Integration point** — `messenger.py:703` (just before the `try_resolve_followup` call at line 707):
```python
from app.modules.bot.services import query_rewriter
from app.core.settings import QUERY_REWRITER_ENABLED

if QUERY_REWRITER_ENABLED:
    session = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
    text_for_search, rewriter_fired = await query_rewriter.rewrite_query(db, page.id, session, text)
    if rewriter_fired:
        context["rewriter_fired"] = True   # picked up by Q3 metrics later
else:
    text_for_search = text

# Existing code continues — but pass text_for_search (not text) into followup + classify:
followup_result = await intent.try_resolve_followup(db, sender_psid, page.id, text_for_search)
# ...
intent_result = await intent.classify_intent(db, text_for_search)
```

**Cost model:** `gpt-4o-mini` at ~150 tokens in / ~15 tokens out. At $0.15/$0.60 per 1M tokens → about **$0.000031 per rewrite**. With the skip-conditions above (~30% of inbound messages), a page with 1000 msgs/day pays ~$0.01/day. Well within the daily cap.

**Rollout:** ship with flag off. Turn on for a canary page first, verify Q3 metrics show `rewriter_fired=true` outcomes are less often `tier=none`, then flip globally.

---

#### B2: Pre-cascade Query Expansion (1 day, gated by `SEARCH_PRE_EXPAND_ENABLED`)

**Current shape** (audited): `query_expansion.expand_query_cached(query)` returns `{"original": query, "keywords": [...], "expanded_text": "<original + keywords + bengali_terms + phonetic_variants>"}`, backed by an in-process `OrderedDict` cache (2000 entries, 24h TTL). It's only used by the embedding-side (Layer 3) today.

**Change:** call it once at the top of `search_products` and pass results to the keyword layers.

```python
# cascade.py: search_products() — right after fast path (find_exact) misses
from app.core.settings import SEARCH_PRE_EXPAND_ENABLED

if SEARCH_PRE_EXPAND_ENABLED:
    expanded = query_expansion.expand_query_cached(query)
    keyword_terms = [query, *expanded.get("keywords", [])]
else:
    keyword_terms = [query]

# Layer 1.5 (find_keyword_contains) already accepts a list-shaped query internally —
# it splits `query.split()` today. Extend it to accept an explicit token list:
kw_hits = await product_search_repo.find_keyword_contains(db, page_id, keyword_terms, limit)

# Layer 2.5 (find_fulltext) benefits from expanded terms via plainto_tsquery on the joined text:
ft_query = " ".join(keyword_terms)
ft_hits = await product_search_repo.find_fulltext(db, page_id, ft_query, limit)
```

**What NOT to change:**
- `expand_query_cached` internals — the in-process cache is fine (single-server design matches the rest of the app; see the audit notes on `core/cache.py`).
- Layer 2 (`find_fuzzy` on pg_trgm) — pg_trgm on a bag of expanded terms performs worse than on the canonical query. Feed it the canonical `query` unchanged.
- Layer 2.7 (`find_by_type_synonyms`) — already uses GIN array overlap against multilingual `product_type_synonyms`. Feeding it more terms could match a wrong type. Keep it on the original query nouns.

**Feature-flag safety:** flag off = current behavior (Layer 3 still calls `expand_query_cached` for its embedding text). Flag on = keyword layers also see expansion. Rollback = one env var.

---

#### B3: Enrichment Prompt Update — Bangla/Banglish Coverage (1 day)

**Constraint note:** Products always uploaded in English. Customers ask in English, Bangla, or Banglish. Bot responds in Bangla. The prompt must produce search terms covering all three input languages so `vec_semantic` matches regardless of query language.

**File:** `app/modules/catalog/services/product_upload_enrichment.py:148-171`

**Extended user prompt** (append the new required keys to the existing JSON schema — preserving all current keys so nothing downstream breaks):
```
Enrich this product data with multilingual synonyms and use cases.

Product: {product.product_name}
Category: {product.category}
Description: {product.description}

Context (fixed):
- The product name is English (always).
- Customers write queries in English, Bangla (Bengali script), or Banglish (romanized Bangla).
- The bot always replies in Bangla.

Generate JSON output:
{
  "product_type_synonyms": ["exact type term", "Bengali term", "Banglish term", ...],
  "synonyms_bangla":   ["নাম1", "নাম2"],
  "synonyms_english":  ["name1", "name2"],
  "synonyms_banglish": ["name_banglish1", "name_banglish2"],
  "use_cases":         ["use1", "use2"],
  "keywords":          ["keyword1", "keyword2"],
  "material":          "material if applicable",
  "season":            "applicable season",

  "name_bn":                "Bengali-script transliteration of the product name (phonetic, not translation)",
  "name_banglish":          "canonical Banglish form of product_name (lowercase, no diacritics)",
  "bangla_search_terms":    ["8-12 Bengali-script phrases a customer might type"],
  "banglish_search_terms":  ["6-8 romanized Bangla phrases the same customer might type"],
  "use_case_bn":            "2-3 sentences (Bangla) describing when/why someone buys this"
}

product_type_synonyms rules: 10-20 SPECIFIC terms naming only what this product physically IS.
Include English, Bengali script, and Banglish phonetic. No attributes (premium/fresh/organic),
no generics (product/item/goods). Examples:
"Keemun Black Tea" → ["black tea","tea","কালো চা","চা","keemun","kalo cha"]
"iPhone 15 Pro" → ["iphone","smartphone","mobile phone","ফোন","মোবাইল"]

name_bn example: "Arong Full Cream Milk" → "আরং ফুল ক্রিম মিল্ক"
name_banglish example: "Arong Full Cream Milk" → "arong full cream milk"
bangla_search_terms example: ["শিশুর দুধ","সকালের নাস্তা","পুষ্টিকর দুধ","ডেইরি পণ্য"]
banglish_search_terms example: ["shishur dudh","sokaler nasta","dairy product"]
```

**Also bump `max_tokens`** from 300 → 600 (line 179 in the actual code). The larger JSON schema needs more headroom.

**semantic_text assembly** — combine with Q1 fix so the keys line up correctly:
```python
english_syns  = enriched_metadata.get("synonyms_english", []) or enriched_metadata.get("synonyms_en", [])
bangla_syns   = enriched_metadata.get("synonyms_bangla", [])
banglish_syns = enriched_metadata.get("synonyms_banglish", [])
use_cases     = enriched_metadata.get("use_cases", [])
bangla_terms  = enriched_metadata.get("bangla_search_terms", [])
banglish_terms= enriched_metadata.get("banglish_search_terms", [])
use_case_bn   = enriched_metadata.get("use_case_bn", "")

semantic_text = (
    f"{' '.join(type_synonyms)} "
    f"{product.description or ''}. "
    f"Synonyms: {', '.join(english_syns + bangla_syns + banglish_syns)}. "
    f"Use cases: {', '.join(use_cases)}. "
    f"বাংলা: {', '.join(bangla_terms + banglish_terms)}. "
    f"{use_case_bn}"
)
```
Everything lands inside `enriched_metadata` JSONB — nothing else in `models.py` changes for B3.

**Migration for existing products:** trigger the existing admin batch-reprocess flow. All previously-live products get re-enriched with the new schema and all three vectors rebuilt. Cost: ~$0.001 per product for LLM + 3 embeddings.

---

### Sprint C — P2 Fixes (cost/performance)

#### C1: Product Search Result Cache (1 day, gated by `SEARCH_RESULT_CACHE_ENABLED`)

**Match the existing in-process cache pattern.** The audit confirmed `core/cache.py` uses an in-process `OrderedDict` keyed by `page_id` for query-embedding caching. `subscription_cache.py` uses a singleton lazy Redis client for per-page state that must be shared across workers. Pick which layer C1 belongs to:

**Recommendation: in-process per-page cache** (matches `core/cache.py:176-185`). Reasons:
1. Search results are non-critical — a stale hit for 10 minutes only affects one worker's customers.
2. No serialization overhead (JSONB round-tripping to Redis).
3. Zero infra risk — no Redis dependency in the search hot path.
4. Multi-worker consistency is fine because catalog updates are rare vs. search reads.

**File:** `app/modules/catalog/services/search/search_cache.py` (new)
```python
"""Per-page LRU cache for resolved product-search results. In-process, matches core/cache.py."""
from collections import OrderedDict
from threading import Lock
from time import monotonic
from typing import Any

_TTL_SECONDS = int(os.getenv("SEARCH_CACHE_TTL_SECONDS", "600"))    # 10 min default
_PAGE_CAP    = int(os.getenv("SEARCH_CACHE_PER_PAGE", "500"))       # LRU cap per page
_PAGE_CACHE_CAP = int(os.getenv("SEARCH_CACHE_PAGES", "500"))       # LRU over pages themselves

_lock = Lock()
_pages: "OrderedDict[str, OrderedDict[str, tuple[float, Any]]]" = OrderedDict()

def _page(page_id: str) -> OrderedDict:
    if page_id not in _pages:
        if len(_pages) >= _PAGE_CACHE_CAP:
            _pages.popitem(last=False)
        _pages[page_id] = OrderedDict()
    return _pages[page_id]

def get(page_id: str, key: str):
    with _lock:
        cache = _page(str(page_id))
        entry = cache.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if monotonic() > expires_at:
            cache.pop(key, None)
            return None
        cache.move_to_end(key)
        return value

def set(page_id: str, key: str, value: Any) -> None:
    with _lock:
        cache = _page(str(page_id))
        if len(cache) >= _PAGE_CAP:
            cache.popitem(last=False)
        cache[key] = (monotonic() + _TTL_SECONDS, value)
        cache.move_to_end(key)

def invalidate_page(page_id: str) -> None:
    with _lock:
        _pages.pop(str(page_id), None)
```

**Cache key** — use the raw query, downcased. Do NOT include the rewritten form (which is stochastic); do include `category`/`min_price`/`max_price` because they change the SQL:
```python
key = f"{query.strip().lower()}|{category or ''}|{min_price or ''}|{max_price or ''}"
```

**Integration** (`cascade.py:search_products`):
```python
from app.modules.catalog.services.search import search_cache
from app.core.settings import SEARCH_RESULT_CACHE_ENABLED

if SEARCH_RESULT_CACHE_ENABLED:
    cache_key = _build_cache_key(query, category, min_price, max_price)
    cached = search_cache.get(str(page_id), cache_key)
    if cached is not None:
        return cached

# ... existing cascade runs ...

if SEARCH_RESULT_CACHE_ENABLED and result["tier"] != "none":
    search_cache.set(str(page_id), cache_key, result)  # do not cache tier="none" — it may become resolvable
```

**Invalidation triggers** — call `search_cache.invalidate_page(page_id)` from:
1. `admin_product_upload.py` — after `approve` and `reject`
2. `product_upload_enrichment.py` — after enrichment sets `review_status = "live"`
3. Stock/price/discount updates in the catalog service (find the update path in `catalog/services/`).

**Why not Redis:** the existing single-worker `core/cache.py` pattern has run in prod without issue. Adding Redis here adds a new failure mode (network partition = stale/missing cache) for a modest gain (workers won't share cache). If we scale to multiple messenger workers later, migrate then — the interface stays the same.

#### C2: Backfill in Fuzzy Layer (0.5 days, gated by `SEARCH_FUZZY_BACKFILL_ENABLED`)

```python
# product_search_repo.py: find_fuzzy() — extend, do not replace
from app.core.settings import SEARCH_FUZZY_BACKFILL_ENABLED

def find_fuzzy(db, page_id, query, limit=5, threshold=0.35):
    strict = _run_similarity_query(db, page_id, query, threshold=threshold, limit=limit)
    if not SEARCH_FUZZY_BACKFILL_ENABLED or len(strict) >= 2:
        return strict

    # Backfill pass — lower threshold, marked as low-confidence via extra field.
    # This does NOT change the tier logic in cascade.py; consumers can inspect
    # r.similarity_score to weight the result.
    already = {r.product.id for r in strict}
    backfill = _run_similarity_query(db, page_id, query, threshold=0.20, limit=limit)
    for r in backfill:
        if r.product.id in already:
            continue
        r.low_confidence = True
        strict.append(r)
        if len(strict) >= limit:
            break
    return strict
```

**Why the threshold isn't fixed** — 0.35 is the current strict floor; 0.20 is the backfill floor. Both are tunable, but the audit showed no code that relies on `SIMILARITY ≥ 0.35` as a business rule elsewhere. Safe to relax under a flag.

---

### Sprint D — Observability, Testing, Rollout Order (1.5 days)

The plan crosses the search hot path. It ships only if every step is measurable and rollback is a single env-var flip.

#### D1: Metrics (already covered by Q3)

Q3 emits one `CostLog` row per resolved search with `operation="product_search_decision"` and structured `extra`. Two SQL queries drive rollout decisions — put them in `docs/reports/search-metrics-queries.sql` so the user can rerun:

```sql
-- Tier distribution over the last 24 hours
SELECT extra->>'tier' AS tier, COUNT(*)
FROM cost_logs
WHERE operation = 'product_search_decision'
  AND created_at > now() - interval '24 hours'
GROUP BY 1;

-- Impact of the rewriter (before vs. after flag-flip)
SELECT
  (extra->>'rewriter_fired')::bool AS rewriter_fired,
  extra->>'tier' AS tier,
  COUNT(*)
FROM cost_logs
WHERE operation = 'product_search_decision'
  AND created_at > now() - interval '24 hours'
GROUP BY 1, 2 ORDER BY 1, 2;
```

#### D2: Tests (existing patterns in `backend/tests/`)

Add three test files that reuse the existing pytest fixtures (`conftest.py` already sets up a test DB per the audit):

| File | Covers | Type |
|------|--------|------|
| `tests/test_search_normalizer.py` | script detection, `normalize_query_variants` output for en/bn/banglish | unit |
| `tests/test_search_cache.py` | in-process cache set/get/invalidate + TTL expiry (use `monotonic` mock) | unit |
| `tests/test_search_hybrid.py` | seed 3 products, run cascade with `SEARCH_HYBRID_ENABLED=true`, verify RRF picks a doc present in both branches | integration |

Skip test infra for Q1 (bug fix) — the existing enrichment tests catch it if we add one assertion on `semantic_text` content.

#### D3: Rollout Order (safe → risky)

Every step is a `merge to develop` + smoke test + flag flip (or immediate merge for Q1/Q2). Roll back with a single env-var revert. Do NOT stack multiple flag flips in one day — leave 24h between each so Q3 metrics separate cause from effect.

| Order | Fix | Flag to flip | Wait before next |
|-------|-----|--------------|------------------|
| 1 | Q1 (`synonyms_en` bug) | none — just merge | 24h |
| 2 | Q2 (feature flags) + Q3 (metrics) | none — instrumentation only | 24h |
| 3 | A1 (type gate) — deployed as no-op | `SEARCH_TYPE_GATE_MODE=hard` (default) | — |
| 4 | A1 flipped to penalty | `SEARCH_TYPE_GATE_MODE=penalty` | 72h to observe tier distribution |
| 5 | B3 (enrichment prompt) — includes admin batch reprocess | none for prompt; run reprocess when ready | 24h (wait for reprocess to finish) |
| 6 | A2 (functional indexes + Layer 1 update) | none — deployed together with reprocess | 24h |
| 7 | B1 (query rewriter) — `recent_turns` column added (DB reset) | `QUERY_REWRITER_ENABLED=true` | 72h |
| 8 | B2 (pre-cascade expansion) | `SEARCH_PRE_EXPAND_ENABLED=true` | 24h |
| 9 | A3 (hybrid + RRF) | `SEARCH_HYBRID_ENABLED=true` | 72h — biggest architectural change |
| 10 | C1 (search cache) | `SEARCH_RESULT_CACHE_ENABLED=true` | 24h |
| 11 | C2 (fuzzy backfill) | `SEARCH_FUZZY_BACKFILL_ENABLED=true` | 24h |

The only step that requires a DB reset is B1 (adds `recent_turns` to `ConversationSession`). Bundle nothing else with it — since A2 no longer touches schema, B1 is a standalone one-column reset.

---

## Part 7 — Priority Order and What Each Fix Resolves

| Fix | Priority | Resolves | Effort | Schema? | Flag |
|-----|----------|----------|--------|---------|------|
| Q1: Fix `synonyms_en` → `synonyms_english` key bug | **P0 (critical)** | Silent recall loss on every product | 0.5h | no | none |
| Q2: Feature flag scaffolding | P0 | Enables safe rollout | 0.5h | no | — |
| Q3: Search-decision metrics via `CostLog.extra` | P0 | Enables measuring every subsequent fix | 2h | no | none |
| A1: Type gate — penalty + long-query bypass | P0 | Failure Case A | 1d | no | `SEARCH_TYPE_GATE_MODE` |
| A2: Cross-script via `enriched_metadata` JSONB | P0 | Failure Case B | 1.5d | no (JSONB + functional indexes) | none |
| A3: Parallel hybrid + RRF | P0 | A + B + partial C | 3d | no | `SEARCH_HYBRID_ENABLED` |
| B1: LLM query rewriter + `recent_turns` column | P1 | Failure Case C | 2.5d | **YES (single column, one reset)** | `QUERY_REWRITER_ENABLED` |
| B2: Pre-cascade query expansion | P1 | Failure Case A (keyword-side too) | 1d | no | `SEARCH_PRE_EXPAND_ENABLED` |
| B3: Enrichment prompt update (extends JSONB) | P1 | Better `vec_semantic` for Bangla / Banglish | 1d | no | none |
| C1: Search result cache (in-process, per-page) | P2 | Cost / latency | 1d | no | `SEARCH_RESULT_CACHE_ENABLED` |
| C2: Fuzzy backfill | P2 | Partial B | 0.5d | no | `SEARCH_FUZZY_BACKFILL_ENABLED` |
| D1: Metrics (delivered by Q3) | P2 | Observability | 0d | no | — |
| D2: Unit + integration tests | P2 | Regression safety | 1d | no | — |
| D3: Staged rollout | P2 | Blast-radius control | 0.5d | no | — |

**Total estimate:** ~14 days of implementation (up from 11.5 — the additions are Sprint 0 quick wins, extra rollout care, and tests). Q1 alone likely delivers the biggest single day-1 recall improvement.

---

## Part 8 — Files to Change

| File | Change | Fix ID |
|------|--------|--------|
| `app/modules/catalog/services/product_upload_enrichment.py` | (Q1) Fix `synonyms_en` → `synonyms_english` key mismatch in `semantic_text` assembly | Q1 |
| `app/modules/catalog/services/product_upload_enrichment.py` | (B3) Extend enrichment prompt with `name_bn`, `name_banglish`, `bangla_search_terms`, `banglish_search_terms`, `use_case_bn`; bump `max_tokens` 300 → 600; extend `semantic_text` assembly | B3 |
| `app/core/settings.py` (or existing settings location) | (Q2) Add feature-flag env reads — 6 booleans, all default `false` | Q2 |
| `app/modules/catalog/services/search/cascade.py` | (Q3) Log `product_search_decision` row via `log_cost(..., extra={...})` at end of `search_products` | Q3 |
| `app/modules/catalog/services/search/cascade.py` | (A1) Replace hard type gate with three-way logic keyed on `SEARCH_TYPE_GATE_MODE`; add long-query bypass | A1 |
| `app/modules/catalog/services/search/cascade.py` | (A3) Add fast-path exact → hybrid branch when `SEARCH_HYBRID_ENABLED`; leave legacy cascade intact | A3 |
| `app/modules/catalog/services/search/cascade.py` | (B2) Call `expand_query_cached` at cascade entry when `SEARCH_PRE_EXPAND_ENABLED`; pass expanded terms to Layer 1.5 + 2.5 | B2 |
| `app/modules/catalog/services/search/cascade.py` | (C1) Wrap entry with cache read; write on non-`none` tier | C1 |
| `app/modules/catalog/services/search/hybrid_search.py` | **New** — parallel keyword + vector branches via `asyncio.gather`, RRF merge (k=60), rank-based tier decision | A3 |
| `app/modules/catalog/services/search/search_cache.py` | **New** — per-page in-process LRU cache, TTL 600s, matches `core/cache.py` pattern | C1 |
| `app/modules/catalog/services/search/adaptive/normalizer.py` | Extend with `detect_script`, `normalize_query_variants` helpers (Unicode range check) | A2 |
| `app/modules/catalog/repositories/product_search_repo.py` | `find_exact`: also match on `enriched_metadata->>'name_bn'` and `enriched_metadata->>'name_banglish'`; `find_fuzzy`: add backfill pass when `SEARCH_FUZZY_BACKFILL_ENABLED` | A2, C2 |
| `app/bootstrap/postgres.py` | Add functional indexes on `LOWER(enriched_metadata->>'name_bn')` and `->>'name_banglish'` (JSONB, no schema change) | A2 |
| `app/models.py` | Add `recent_turns` JSONB column to `ConversationSession` (default `list`) — **only schema change in plan** | B1 |
| `app/modules/bot/services/messenger.py` | Wire `query_rewriter` **before** `try_resolve_followup`; append inbound + reply to `session.recent_turns` (cap 5); invalidate `search_cache` on catalog updates | B1, C1 |
| `app/modules/bot/services/query_rewriter.py` | **New** — LLM rewriter following `call_openai(..., critical=True)` pattern; cost logged via `log_cost`; degrades gracefully on `CircuitOpenError` | B1 |
| `app/modules/catalog/routers/admin_product_upload.py` | Call `search_cache.invalidate_page(page_id)` after approve/reject | C1 |
| `tests/test_search_normalizer.py` | **New** — unit tests for script detection + variants | D2 |
| `tests/test_search_cache.py` | **New** — unit tests for cache set/get/invalidate/TTL | D2 |
| `tests/test_search_hybrid.py` | **New** — integration test seeding products and asserting RRF top-1 | D2 |
| `docs/reports/search-metrics-queries.sql` | **New** — canned SQL for Q3 metrics review | D1 |

---

## Part 9 — Things We Have That the Reference System Does NOT

These are genuine advantages of our system. Do not remove or degrade:

| Our Advantage | Why It Is Better |
|--------------|-----------------|
| Three vectors per product (vec_identity + vec_semantic + vec_full) | Reference uses one vector per chunk. Ours allows intent-aware weighting. |
| Tiered response (found / choose / similar / none) | Reference returns ranked list; we translate into conversational Bangla replies. |
| 6-stage intent classification with cost ladder | Reference always runs retrieval; we skip entirely for greetings/off-topic. |
| GIN synonym array + Layer 2.7 | Reference has no product-type-synonym concept; ours handles vague category queries. |
| Per-page product isolation | Reference is single-tenant; ours supports many shops on one platform. |
| Intent cache with embedding similarity | Reference has no intent caching; ours saves LLM calls for repeat non-product queries. |

---

## Part 10 — DB Reset Note (revised after codebase audit)

Only **one** fix in this plan requires a DB reset: **B1** adds a single nullable `recent_turns` JSONB column to `conversation_sessions`. Every other change either extends the existing `products.enriched_metadata` JSONB (no schema change) or edits Python only.

Per project rule (see `MEMORY.md` — `feedback-db-schema-changes.md`): any add/update/delete of a column or table wipes the affected table via CASCADE, then `create_all` rebuilds + reseeds. `conversation_sessions` has no downstream FKs to preserve — the reset is contained to that table and any orphaned session rows are discarded (customers get fresh sessions on next message, which is safe).

- Branch: `feature/search-overhaul`
- Reset happens **once**, when B1 merges (step 7 in Sprint D's rollout order)
- Merge order: **Q1 → Q2+Q3 → A1 → B3 → A2 → B1 (reset) → B2 → A3 → C1 → C2**
- Existing products need re-enrichment after B3 lands (via existing admin batch reprocess in `adaptive/admin_service.py`) — cost is ~$0.001 per product for LLM + 3 embeddings

**Do NOT bundle changes into a bigger reset** even if it feels tidier — smaller, ordered merges keep the Q3 metrics interpretable and rollback surgical.
