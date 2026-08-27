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
import re

from app import models
from app.shared import convo_log
from app.core import cache
from app.modules.catalog.repositories import product_search_repo
from app.modules.catalog.services.search.adaptive import search as adaptive_search
from app.modules.catalog.services.search.adaptive import query_expansion

FUZZY_THRESHOLD = 0.35
SEMANTIC_SIMILAR_THRESHOLD = 0.30
CLOSE_SCORE_MARGIN = 0.1

# Stop words stripped when extracting product-type nouns for Layer 0 / type gate.
_NOUN_STOP_WORDS = frozenset({
    "the", "are", "you", "have", "want", "sell", "selling", "looking", "for",
    "any", "what", "can", "get", "give", "did", "does", "do", "is", "was",
    "has", "had", "will", "would", "could", "should", "may", "might",
    "your", "our", "their", "this", "that", "these", "those", "with",
    "from", "about", "there", "here", "been", "being", "please", "need",
    "want", "like", "also", "just", "আছে", "আছেন", "কি", "কী", "আপনার",
    "কোনো", "কোন", "দিন", "দেন", "বলুন", "চাই", "চাও", "নেই",
})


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
    name_hits = 0
    sem_hits = 0
    for w in words:
        boundary = re.compile(r'(?<![a-z])' + re.escape(w) + r'(?![a-z])')
        if boundary.search(name_cat):
            name_hits += 1
        elif w in semantic:
            sem_hits += 1
    total = len(words)
    return min(1.0, (name_hits * 3 + sem_hits) / (total * 3))


def _resolve_tier(scored: list[tuple], layer: str, found_tier: str, limit: int) -> dict:
    """Given (product, score) pairs already sorted best-first, decide between a
    single clear winner (found_tier) and a disambiguation set (tier="choose")."""
    top_score = scored[0][1]
    close = [(p, s) for p, s in scored if (top_score - s) <= CLOSE_SCORE_MARGIN]

    if len(close) >= 2:
        results = [_serialize(p, s, layer) for p, s in close[:limit]]
        return {"results": results, "match_layer": layer, "tier": "choose"}

    p, s = scored[0]
    return {"results": [_serialize(p, s, layer)], "match_layer": layer, "tier": found_tier}


def _resolve_multi_vector_hits(hits: list[adaptive_search.SearchHit], limit: int) -> dict:
    """Multi-vector version of _resolve_tier — decides found vs similar vs choose
    from the hits' combined_score distribution.

    Thresholds:
        >= 0.70  → found  (confident single match)
        >= 0.65  → choose (confident but ambiguous — show options)
        >= 0.55  → similar (weak/adjacent match — hedge the response)
        <  0.55  → similar (too weak to present as a real match)
    """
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
) -> dict:
    normalized = query.strip().lower()
    query_words = [
        w for w in normalized.split()
        if len(w) >= 3
        and w not in ("the", "are", "you", "have", "want", "sell", "selling",
                      "looking", "for", "any", "what", "can", "get", "give")
    ]

    # Extract product-type nouns (includes bigrams) for the type synonym layer and type gate.
    query_nouns = _extract_query_nouns(query)

    # ---- Layer 1: EXACT ----
    exact_matches = product_search_repo.find_exact(
        db, page_id, normalized, category, min_price, max_price, limit
    )
    if exact_matches:
        scored = [(p, 1.0) for p in exact_matches]
        return _resolve_tier(scored, "exact", "found", limit)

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
            return _resolve_tier(scored, "keyword_contains", "found", limit)

    # ---- Layer 2: FUZZY (pg_trgm) ----
    fuzzy_matches = product_search_repo.find_fuzzy(
        db, page_id, normalized, category, min_price, max_price, FUZZY_THRESHOLD, limit
    )
    if fuzzy_matches:
        scored = [(p, float(sim)) for p, sim in fuzzy_matches]
        return _resolve_tier(scored, "fuzzy", "found", limit)

    # ---- Layer 2.5: FULLTEXT SEARCH on semantic_text ----
    try:
        fulltext_matches = product_search_repo.find_fulltext(
            db, page_id, normalized, category, min_price, max_price, limit
        )

        if fulltext_matches:
            scored = [(p, 0.75) for p in fulltext_matches]
            return _resolve_tier(scored, "fulltext", "found", limit)
    except Exception:
        db.rollback()

    # ---- Layer 2.7: TYPE SYNONYM FALLBACK (category-level queries only) ----
    # Only fires for short/vague queries (≤2 single content words, e.g. "tea", "black tea").
    # Specific product names (3+ words like "Yunnan Gold Black Tea") skip this layer so
    # Layer 1 exact / Layer 1.5 keyword / vector have a fair shot at the precise match.
    single_word_nouns = [n for n in query_nouns if " " not in n]
    if query_nouns and len(single_word_nouns) <= 2:
        type_hits = product_search_repo.find_by_type_synonyms(
            db, page_id, query_nouns, category, min_price, max_price, limit
        )
        if type_hits:
            scored = [(p, 0.85) for p in type_hits]
            return _resolve_tier(scored, "type_synonym", "found", limit)

    # ---- Layer 3: ADAPTIVE HYBRID MULTI-VECTOR ----
    expansion = query_expansion.expand_query_cached(query)
    expanded_text = expansion.get("expanded_text", query)

    query_vector = cache.get_cached_embedding(str(page_id), expanded_text, category)
    if query_vector is None:
        query_vector = adaptive_search.embed_query(expanded_text)
        convo_log.record_llm(adaptive_search.EMBEDDING_MODEL, len(expanded_text.split()), 0, kind="embedding")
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

    if hits:
        # Type gate: if the top hit's type synonyms don't overlap with the query nouns,
        # the vector matched on semantic similarity alone (e.g. tea matching a
        # chocolate query). Force tier=none so the customer isn't told we have
        # something we don't. Only applies to products that have been enriched with
        # type synonyms; products with empty synonyms bypass the gate (legacy data).
        if query_nouns:
            top = hits[0]
            top_syns = set(s.lower() for s in top.product_type_synonyms)
            if top_syns and not any(n in top_syns for n in query_nouns):
                return {
                    "results": [],
                    "match_layer": "adaptive",
                    "tier": "none",
                    "message": "No matching products found",
                }
        return _resolve_multi_vector_hits(hits, limit)

    return {
        "results": [],
        "match_layer": "adaptive",
        "tier": "none",
        "message": "No matching or closely related products found",
    }
