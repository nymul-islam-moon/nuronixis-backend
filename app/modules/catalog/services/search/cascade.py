"""Product search: a 4-layer cascade that escalates to a more expensive layer only
when the cheaper one finds nothing.

    Layer 1    EXACT      — case-insensitive product_name equality (no LLM/embedding)
    Layer 1.5  KEYWORD    — ILIKE on product_name + category + semantic_text, reranked
    Layer 2    FUZZY      — pg_trgm trigram similarity on product_name
    Layer 2.5  FULLTEXT   — Postgres full-text search on semantic_text
    Layer 3    ADAPTIVE   — hybrid multi-vector (identity + semantic + full + keyword)
                            via app.services.adaptive.search

All layers are scoped by page_id — Products belong to a Page (a Facebook
shop). A merchant customer with multiple pages gets a separate catalog per
page, so search never leaks products across pages.

Entry point:
    search_products(db, page_id, query, category=None, limit=5,
                    min_price=None, max_price=None) -> dict
"""
import contextvars
import re

from app import models
from app.shared import llm_cost_tracker
from app.core import cache
from app.core.settings import settings
from app.modules.catalog.repositories import product_search_repo
from app.modules.catalog.services.search.adaptive import search as adaptive_search
from app.modules.catalog.services.search.adaptive import query_expansion

FUZZY_THRESHOLD = 0.35
SEMANTIC_SIMILAR_THRESHOLD = 0.30
CLOSE_SCORE_MARGIN = 0.1

# A1 — score penalty applied when the top hit's type synonyms don't overlap
# the query nouns. Calibrated against the 0.65 / 0.70 tier boundaries: a
# 0.72 real match becomes 0.57 (still surfaces as `similar`); a 0.68 weak
# match becomes 0.53 (correctly demoted).
_SYNONYM_GATE_PENALTY = 0.15
# Minimum keyword-match score to return results from semantic-text-capable
# layers (1.5 keyword_contains, 2.5 fulltext). Score of 0.33 means every
# query word appeared only in semantic_text, not in product_name/category —
# those are unreliable for product-type queries ("computer" in a grocery
# catalog) and must fall through to the type-gate layers (2.7 / 3).
_KEYWORD_SEMANTIC_MIN = 0.34
# A1 — queries longer than this look use-case / descriptive; skip the type
# gate entirely under penalty mode.
_USE_CASE_QUERY_TOKENS = 5

# Unicode range for Bengali script (used by Q3 metrics + downstream normalizer).
_BENGALI_RANGE_START = 0x0980
_BENGALI_RANGE_END = 0x09FF


def _has_bangla_script(text: str) -> bool:
    return any(_BENGALI_RANGE_START <= ord(c) <= _BENGALI_RANGE_END for c in text or "")

# Stop words stripped when extracting product-type nouns for Layer 0 / type gate.
# Words that ask HOW or WHICH, not WHAT: "what kind of rice", "other varieties of dal", "anything to eat".
# Left in, they make one product look like a better match than the rest of its kind.
_FILLER_WORDS = frozenset({
    "kind", "kinds", "type", "types", "sort", "sorts", "variety", "varieties", "other", "others",
    "some", "something", "anything", "available", "show", "which", "more", "all", "item", "items",
    "product", "products", "got", "options", "option", "ache", "ase", "ki", "kono", "kichu",
})

_NOUN_STOP_WORDS = frozenset({
    "the", "are", "you", "have", "want", "sell", "selling", "looking", "for",
    "any", "what", "can", "get", "give", "did", "does", "do", "is", "was",
    "has", "had", "will", "would", "could", "should", "may", "might",
    "your", "our", "their", "this", "that", "these", "those", "with",
    "from", "about", "there", "here", "been", "being", "please", "need",
    "want", "like", "also", "just", "আছে", "আছেন", "কি", "কী", "আপনার",
    "কোনো", "কোন", "দিন", "দেন", "বলুন", "চাই", "চাও", "নেই",
}) | _FILLER_WORDS

# The AI picks among the products itself, so it asks for every good match ("wide"), not just the top one.
_WIDE: contextvars.ContextVar[bool] = contextvars.ContextVar("search_wide", default=False)
# Wide multi-vector results: keep the hits within _WIDE_SPREAD of the best one, never below _WIDE_FLOOR, so a
# strong match does not drag in loosely related products and a modest best match still keeps its neighbours.
_WIDE_FLOOR = 0.45
_WIDE_SPREAD = 0.12
# Typo matching (pg_trgm) needs a few letters: "hi" or "ok" are near many short names.
_FUZZY_MIN_CHARS = 4


def _serialize(product: models.Product, relevance_score: float, match_layer: str) -> dict:
    return {
        "id": str(product.id),
        "product_name": product.product_name,
        "category": product.category,
        "price": product.price,
        "discount_price": product.discount_price,
        "stock": product.stock,
        "post_link": product.post_link,
        "relevance_score": relevance_score,
        "match_layer": match_layer,
    }


def _serialize_hit(hit: adaptive_search.SearchHit, layer: str) -> dict:
    return {
        "id": hit.product_id,
        "product_name": hit.product_name,
        "category": hit.category,
        "price": hit.price,
        "discount_price": hit.discount_price,
        "stock": hit.stock,
        "post_link": hit.post_link,
        "relevance_score": hit.combined_score,
        "match_layer": layer,
        "score_breakdown": {
            "identity": hit.score_identity,
            "semantic": hit.score_semantic,
            "full": hit.score_full,
            "keyword": hit.score_keyword,
        },
        "match_reason": hit.match_reason,
    }


def _extract_query_nouns(query: str) -> list[str]:
    """Extract product-type nouns from a user query for Layer 0 GIN lookup and the type gate.

    Returns individual content words (len >= 2, not stop words) PLUS consecutive
    bigrams so compound names like "ice cream" or "black tea" match stored synonyms.
    All terms are lowercased to match the stored synonym case."""
    normalized = query.strip().lower()
    # Strip punctuation characters that shouldn't be part of a synonym
    normalized = re.sub(r"[?!.,;:'\"]", "", normalized)
    tokens = [w for w in normalized.split() if len(w) >= 2 and w not in _NOUN_STOP_WORDS]
    terms = list(tokens)
    # Add bigrams so "ice cream", "black tea", "dark chocolate" match as a phrase
    for i in range(len(tokens) - 1):
        terms.append(f"{tokens[i]} {tokens[i + 1]}")
    return terms


def _score_keyword_match(product: models.Product, words: list[str]) -> float:
    """Score 0-1 for keyword relevance.

    Name/category word-boundary hits count 3× vs semantic_text substring hits so
    a product whose name contains all query words (score → 1.0) clearly outscores
    one that only matches via enriched prose (score ≤ 0.33). This prevents the
    CLOSE_SCORE_MARGIN from pulling unrelated products into tier=choose when the
    query is a specific product name."""
    name_cat = " ".join(filter(None, [product.product_name, product.category])).lower()
    semantic = (product.semantic_text or "").lower()
    # Gap 5 — also score against Bangla name fields so Bengali queries rank
    # correctly when the product was found via enriched_metadata.
    em = product.enriched_metadata or {}
    name_bn = (em.get("name_bn") or "").lower()
    _bt = em.get("bangla_search_terms") or ""
    bangla_terms = (" ".join(_bt) if isinstance(_bt, list) else _bt).lower()
    name_hits = 0
    sem_hits = 0
    for w in words:
        # Allow optional trailing 's'/'es' so "banana" matches "Bananas", "mango" matches "mangoes" etc.
        boundary = re.compile(r'(?<![a-z])' + re.escape(w) + r'(?:e?s)?(?![a-z])', re.IGNORECASE)
        if boundary.search(name_cat) or w in name_bn or w in bangla_terms:
            name_hits += 1
        elif boundary.search(semantic):
            sem_hits += 1
    total = len(words)
    return min(1.0, (name_hits * 3 + sem_hits) / (total * 3))


# Variants of one product share their text and vectors, so they score alike. Search keeps the best hit of
# each product (the bot lists every option of it anyway) and over-fetches so other products keep their places.
VARIANT_FETCH_FACTOR = 3
MAX_FETCH = 30


def _one_per_product(items: list, key) -> list:
    """Keep the first (best) item of each product, in order."""
    seen: set = set()
    out = []
    for item in items:
        k = key(item)
        if k in seen:
            continue
        seen.add(k)
        out.append(item)
    return out


def _one_hit_per_product(db, page_id, hits: list) -> list:
    from app.modules.catalog.services import product_service
    keys = product_service.group_keys_for_ids(db, page_id, [h.product_id for h in hits])
    return _one_per_product(hits, lambda h: keys.get(str(h.product_id), str(h.product_id)))


def _resolve_tier(
    scored: list[tuple], layer: str, found_tier: str, limit: int,
    *, budget_active: bool = False,
) -> dict:
    """Given (product, score) pairs already sorted best-first, decide between a
    single clear winner (found_tier) and a disambiguation set (tier="choose").

    When budget_active is True (customer supplied min/max_price), any ≥2-result
    set is rendered as "choose" — the repo has already price-filtered the pool,
    so all remaining candidates are what the customer explicitly asked to see.
    Collapsing to a single "found" here hides options the customer wants to
    compare (see conversations.jsonl 2026-09-07 oil<৳200 case)."""
    scored = _one_per_product(scored, lambda ps: ps[0].group_key or str(ps[0].id))
    if (budget_active or _WIDE.get()) and len(scored) >= 2:
        results = [_serialize(p, s, layer) for p, s in scored[:limit]]
        return {"results": results, "match_layer": layer, "tier": "choose"}

    top_score = scored[0][1]
    close = [(p, s) for p, s in scored if (top_score - s) <= CLOSE_SCORE_MARGIN]

    if len(close) >= 2:
        results = [_serialize(p, s, layer) for p, s in close[:limit]]
        return {"results": results, "match_layer": layer, "tier": "choose"}

    p, s = scored[0]
    return {"results": [_serialize(p, s, layer)], "match_layer": layer, "tier": found_tier}


def _resolve_multi_vector_hits(
    hits: list[adaptive_search.SearchHit], limit: int,
    *, budget_active: bool = False,
) -> dict:
    """Multi-vector version of _resolve_tier — decides found vs similar vs choose
    from the hits' combined_score distribution.

    Thresholds:
        >= 0.70  → found  (confident single match)
        >= 0.65  → choose (confident but ambiguous — show options)
        >= 0.55  → similar (weak/adjacent match — hedge the response)
        <  0.55  → similar (too weak to present as a real match)

    Budget override: when the customer supplied a min/max_price, any ≥2-hit
    result is rendered as "choose". Same rationale as _resolve_tier — the
    price filter has already narrowed the pool to what they want to compare.
    """
    if (budget_active or _WIDE.get()) and len(hits) >= 2:
        if not budget_active:            # wide: every hit close to the best one, the AI decides
            floor = max(_WIDE_FLOOR, hits[0].combined_score - _WIDE_SPREAD)
            hits = [h for h in hits if h.combined_score >= floor] or hits[:1]
        return {
            "results": [_serialize_hit(h, "adaptive") for h in hits[:limit]],
            "match_layer": "adaptive",
            "tier": "choose",
        }

    top = hits[0].combined_score

    # Only offer multiple-choice disambiguation when the match is genuinely strong.
    # A weak top score with close neighbours means false positives, not real options.
    if top >= 0.65:
        close = [h for h in hits if (top - h.combined_score) <= CLOSE_SCORE_MARGIN]
        if len(close) >= 2:
            return {
                "results": [_serialize_hit(h, "adaptive") for h in close[:limit]],
                "match_layer": "adaptive",
                "tier": "choose",
            }

    outcome_tier = "found" if top >= 0.70 else "similar"
    return {
        "results": [_serialize_hit(hits[0], "adaptive")],
        "match_layer": "adaptive",
        "tier": outcome_tier,
    }


async def search_products(
    db,
    page_id,
    query: str,
    category: str | None = None,
    limit: int = 5,
    min_price: float | None = None,
    max_price: float | None = None,
    attributes: dict | None = None,
    vertical_hint: str | None = None,
    wide: bool = False,
) -> dict:
    """Public entry — thin wrapper around _run_cascade that owns caching.

    wide=True returns every good match instead of collapsing to one clear winner (the AI chooses among them).

    `attributes` is a schema-typed dict of structured filters extracted upstream
    by the query analyzer (taste, dietary, cuisine, meal, spice/sweet ranges,
    device_type, brand, symptom_category, etc. — vocabulary depends on the
    page's business_types). The attribute-filter layer runs before vector search.

    `vertical_hint` names the business_type the analyzer inferred for this
    query (e.g., "electronics" when the customer asks "any gaming laptops?").
    Used as a SOFT boost in ranking — same-vertical products win ties. Never a
    hard exclusion so cross-vertical matches in mixed stores still surface.
    """
    context: dict = {}

    # C1 — check search-result cache first.
    cache_key = None
    if settings.SEARCH_RESULT_CACHE_ENABLED:
        from app.modules.catalog.services.search import search_cache
        cache_key = search_cache.build_key(query + ("\x00wide" if wide else ""), category, min_price, max_price,
                                           attributes, vertical_hint)
        cached = search_cache.get(str(page_id), cache_key)
        if cached is not None:
            context["cache_hit"] = True
            return cached

    token = _WIDE.set(wide)
    try:
        result = await _run_cascade(
            db, page_id, query, category, min(limit * VARIANT_FETCH_FACTOR, max(MAX_FETCH, limit)),
            min_price, max_price, context,
            attributes=attributes,
            vertical_hint=vertical_hint,
        )
    finally:
        _WIDE.reset(token)
    result["results"] = result.get("results", [])[:limit]

    if settings.SEARCH_RESULT_CACHE_ENABLED and cache_key is not None and result.get("tier") != "none":
        from app.modules.catalog.services.search import search_cache
        search_cache.set(str(page_id), cache_key, result)

    return result


async def _run_cascade(
    db,
    page_id,
    query: str,
    category: str | None,
    limit: int,
    min_price: float | None,
    max_price: float | None,
    context: dict,
    *,
    attributes: dict | None = None,
    vertical_hint: str | None = None,   # consumed by Phase 4 ranking boost
) -> dict:
    budget_active = min_price is not None or max_price is not None
    # Phase 4 — schema-agnostic active-attributes check. Any non-empty value in
    # the dict counts; the repo's schema-driven filter engine decides which
    # keys are real and how to apply them per the SchemaRegistry.
    attributes_active = bool(attributes) and any(
        v not in (None, "", [], {}) for v in attributes.values()
    )
    normalized = query.strip().lower()
    query_words = [
        w for w in normalized.split()
        if len(w) >= 3
        and w not in ("the", "are", "you", "have", "want", "sell", "selling",
                      "looking", "for", "any", "what", "can", "get", "give")
        and w not in _FILLER_WORDS
    ]

    # Extract product-type nouns (includes bigrams) for the type synonym layer and type gate.
    query_nouns = _extract_query_nouns(query)

    # B2 — resolve expansion once so keyword layers can reuse it AND
    # Layer 3 avoids computing it a second time. Only feeds keyword layers
    # when the flag is on; Layer 3 always uses the expanded text for its
    # embedding.
    expansion = query_expansion.expand_query_cached(query)
    expanded_text = expansion.get("expanded_text", query)
    expanded_keywords = list(expansion.get("keywords") or [])
    if settings.SEARCH_PRE_EXPAND_ENABLED and expanded_keywords:
        # Fold cheap expanded terms into keyword-layer inputs. Preserve original
        # words at the front so name-match scoring still favors exact matches.
        merged = list(dict.fromkeys([w for w in query_words] + [k.lower() for k in expanded_keywords if len(k) >= 3]))
        query_words = merged

    # ---- Layer 1: EXACT ----
    exact_matches = product_search_repo.find_exact(
        db, page_id, normalized, category, min_price, max_price, limit
    )
    if exact_matches:
        scored = [(p, 1.0) for p in exact_matches]
        return _resolve_tier(scored, "exact", "found", limit, budget_active=budget_active)

    # ---- Layer 1.2: STRUCTURED ATTRIBUTE FILTER (Phase 2) ----
    # Only runs when the query analyzer extracted concrete attribute constraints
    # ("spicy", "vegan", "gluten-free", "spice_level ≤ 2", etc). Deterministic
    # JSONB filtering — hits any product whose enriched_metadata.attributes
    # matches, regardless of whether the descriptor appears in product_name.
    # This is what turns "do you have anything spicy" into hits across Sriracha,
    # Kimchi, Chili Sauce, etc — not just products literally named "Spicy X".
    if attributes_active:
        attr_matches = product_search_repo.find_by_attributes(
            db, page_id, attributes, category, min_price, max_price, limit,
            vertical_hint=vertical_hint,
        )
        if attr_matches:
            # All matches equally satisfy the attribute constraint — score 1.0
            # so the tier resolver's close-match logic (all == top) renders as
            # choose when ≥2 hits, found when 1.
            scored = [(p, 1.0) for p in attr_matches[:limit]]
            # Treat budget_active as True so ≥2 hits always render as choose
            # (customer explicitly narrowed by attribute; collapsing to 1 hides
            # options — same rationale as the budget branch).
            return _resolve_tier(scored, "attribute", "found", limit, budget_active=True)
        # else fall through — customer asked for "vegan noodles" but we have no
        # vegan noodles; try keyword/vector on "noodles" so we can still surface
        # the closest thing and tell them.

    # ---- Layer 1.5: KEYWORD CONTAINS ----
    # Searches product_name, category, AND semantic_text so Bengali/Banglish queries
    # can match LLM-enriched synonyms without falling all the way through to Layer 3.
    if query_words:
        # Over-fetch (repo returns limit * 3) so we can rerank by keyword hit ratio, then take the top `limit`.
        keyword_matches = product_search_repo.find_keyword_contains(
            db, page_id, query_words, category, min_price, max_price, limit
        )
        if keyword_matches:
            scored = sorted(
                [(p, _score_keyword_match(p, query_words)) for p in keyword_matches],
                key=lambda x: x[1],
                reverse=True,
            )[:limit]
            if scored[0][1] >= _KEYWORD_SEMANTIC_MIN:
                return _resolve_tier(scored, "keyword_contains", "found", limit, budget_active=budget_active)
            # All hits are semantic_text-only (score 0.33) — fall through to
            # type-aware layers so out-of-catalog queries (e.g. "computer" in a
            # grocery store) reach the type gate instead of returning false positives.

    # ---- Layer 2: FUZZY (pg_trgm) ----
    fuzzy_matches = product_search_repo.find_fuzzy(
        db, page_id, normalized, category, min_price, max_price, FUZZY_THRESHOLD, limit
    ) if len(normalized.replace(" ", "")) >= _FUZZY_MIN_CHARS else []
    if fuzzy_matches:
        scored = [(p, float(sim)) for p, sim in fuzzy_matches]
        return _resolve_tier(scored, "fuzzy", "found", limit, budget_active=budget_active)

    # ---- Layer 2.5: FULLTEXT SEARCH on semantic_text ----
    # B2 — when pre-expansion is enabled, feed plainto_tsquery the expanded
    # text so Bangla / Banglish variants can hit the ts_vector without a
    # separate LLM call at this layer.
    fulltext_query = expanded_text if settings.SEARCH_PRE_EXPAND_ENABLED else normalized
    try:
        fulltext_matches = product_search_repo.find_fulltext(
            db, page_id, fulltext_query, category, min_price, max_price, limit
        )

        if fulltext_matches:
            if query_words:
                # Verify fulltext hits have at least one name/category word match,
                # same gate as Layer 1.5 — prevents semantic_text-only fulltext
                # hits (e.g. "computer" matching "order via computer") from
                # bypassing the type gate in layers 2.7 / 3.
                ft_scored = sorted(
                    [(p, _score_keyword_match(p, query_words)) for p in fulltext_matches],
                    key=lambda x: x[1], reverse=True,
                )[:limit]
                if ft_scored[0][1] >= _KEYWORD_SEMANTIC_MIN:
                    scored = [(p, 0.75) for p, _ in ft_scored]
                    return _resolve_tier(scored, "fulltext", "found", limit, budget_active=budget_active)
                # semantic_text-only fulltext hits; fall through to type gate
            else:
                scored = [(p, 0.75) for p in fulltext_matches]
                return _resolve_tier(scored, "fulltext", "found", limit, budget_active=budget_active)
    except Exception:
        db.rollback()

    # ---- Layer 2.7: TYPE SYNONYM FALLBACK (category-level queries only) ----
    # Only fires for short/vague queries (≤2 single content words, e.g. "tea", "black tea").
    # Specific product names (3+ words like "Yunnan Gold Black Tea") skip this layer so
    # Layer 1 exact / Layer 1.5 keyword / vector have a fair shot at the precise match.
    # catalog_type_miss: True when this layer was tried and found nothing — the catalog
    # has no products of this type (e.g. "computer" in a grocery store). Used below to
    # hard-reject Layer 3 results that are unrelated to the query type.
    catalog_type_miss = False
    single_word_nouns = [n for n in query_nouns if " " not in n]
    if query_nouns and len(single_word_nouns) <= 2:
        type_hits = product_search_repo.find_by_type_synonyms(
            db, page_id, query_nouns, category, min_price, max_price, limit
        )
        if type_hits:
            scored = [(p, 0.85) for p in type_hits]
            return _resolve_tier(scored, "type_synonym", "found", limit, budget_active=budget_active)
        else:
            catalog_type_miss = True

    # ---- Layer 3: ADAPTIVE HYBRID MULTI-VECTOR ----
    # expansion already computed above (B2 fold).
    query_vector = cache.get_cached_embedding(str(page_id), expanded_text, category)
    if query_vector is None:
        query_vector = adaptive_search.embed_query(expanded_text)
        llm_cost_tracker.record_llm(adaptive_search.EMBEDDING_MODEL, len(expanded_text.split()), 0, kind="embedding")
        cache.set_cached_embedding(str(page_id), expanded_text, query_vector, category)

    hits = adaptive_search.multi_vector_search(
        db,
        page_id=page_id,
        query=query,
        category=category,
        limit=limit,
        query_vector=query_vector,
        min_price=min_price,
        max_price=max_price,
    )

    hits = _one_hit_per_product(db, page_id, hits)
    if hits:
        # A1 — Type gate: if the top hit's type synonyms don't overlap the
        # query nouns, the vector matched on semantic similarity alone.
        # When catalog_type_miss is True (Layer 2.7 found no products of this
        # type in the catalog), always hard-reject — the catalog doesn't carry
        # this product and Layer 3 is returning a random nearest neighbour.
        # For enriched products whose synonyms don't match: apply penalty or
        # hard gate depending on SEARCH_TYPE_GATE_MODE.
        if query_nouns:
            top = hits[0]
            top_syns = set(s.lower() for s in (top.product_type_synonyms or []))
            has_overlap = bool(top_syns) and any(n in top_syns for n in query_nouns)

            if not has_overlap:
                if catalog_type_miss:
                    # Catalog doesn't carry this product type at all — reject.
                    context["type_gate_penalized"] = True
                    return {
                        "results": [],
                        "match_layer": "adaptive",
                        "tier": "none",
                        "message": "No matching products found",
                    }
                if top_syns:
                    # Product has synonyms but they don't match the query —
                    # apply penalty or hard gate per mode setting.
                    mode = settings.SEARCH_TYPE_GATE_MODE
                    if mode == "penalty":
                        if len(query.split()) > _USE_CASE_QUERY_TOKENS:
                            context["type_gate_bypassed"] = True
                        else:
                            top.combined_score = max(0.0, top.combined_score - _SYNONYM_GATE_PENALTY)
                            context["type_gate_penalized"] = True
                            hits.sort(key=lambda h: h.combined_score, reverse=True)
                            if hits[0].combined_score < SEMANTIC_SIMILAR_THRESHOLD:
                                return {
                                    "results": [],
                                    "match_layer": "adaptive",
                                    "tier": "none",
                                    "message": "No matching products found",
                                }
                    else:  # legacy "hard" mode
                        return {
                            "results": [],
                            "match_layer": "adaptive",
                            "tier": "none",
                            "message": "No matching products found",
                        }
        return _resolve_multi_vector_hits(hits, limit, budget_active=budget_active)

    return {
        "results": [],
        "match_layer": "adaptive",
        "tier": "none",
        "message": "No matching or closely related products found",
    }
