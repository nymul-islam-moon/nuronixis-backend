"""Product search: a 4-layer cascade that escalates to a more expensive layer only
when the cheaper one finds nothing.

    Layer 1    EXACT      — case-insensitive product_name equality (no LLM/embedding)
    Layer 1.5  KEYWORD    — SQL ILIKE contains on product_name / category
    Layer 2    FUZZY      — pg_trgm trigram similarity on product_name
    Layer 2.5  FULLTEXT   — Postgres full-text search on semantic_text
    Layer 3    ADAPTIVE   — hybrid multi-vector (identity + semantic + full + keyword)
                            via app.services.adaptive.search

All layers are scoped by page_id — Products belong to a Page (a Facebook
shop). A merchant customer with multiple pages gets a separate catalog per
page, so search never leaks products across pages.

Price constraints (min_price / max_price) are applied at every layer so
"tea under 400 taka" never surfaces a ৳434 product.

Entry point:
    search_products(db, page_id, query, category=None, limit=5,
                    min_price=None, max_price=None) -> dict
"""
import re
from decimal import Decimal

from sqlalchemy import func

from app import cache, convo_log, models
from app.services.adaptive import search as adaptive_search
from app.services.adaptive import query_expansion

FUZZY_THRESHOLD = 0.35
SEMANTIC_SIMILAR_THRESHOLD = 0.30
CLOSE_SCORE_MARGIN = 0.1

# Words stripped from the query before keyword/fuzzy matching
_STOP_WORDS = frozenset((
    "the", "are", "you", "have", "want", "sell", "selling", "looking",
    "for", "any", "what", "can", "get", "give", "do", "did", "is", "in",
    "a", "an", "i", "we", "me", "my", "your", "their",
    # price-related noise words — numbers are stripped separately
    "taka", "tk", "under", "below", "within", "budget", "price", "range",
    "above", "over", "between", "theke", "to",
    "around", "about", "approximately", "roughly", "nearly", "kachakachi",
    "টাকা", "নিচে", "মধ্যে", "বাজেট", "থেকে", "উপরে", "বেশি", "কাছাকাছি", "প্রায়",
))


def _serialize(product: models.Product, relevance_score: float, match_layer: str) -> dict:
    return {
        "id": str(product.id),
        "product_name": product.product_name,
        "category": product.category,
        "price": product.price,
        "discount_price": product.discount_price,
        "stock": product.stock,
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


def _base_query(db, page_id, category: str | None):
    q = db.query(models.Product).filter(models.Product.page_id == page_id)
    if category:
        q = q.filter(func.lower(models.Product.category) == category.strip().lower())
    return q


def _apply_price_filter(q, min_price, max_price):
    """Apply min/max price filters to a SQLAlchemy query using the effective price
    (discount_price when set, otherwise price)."""
    if min_price is None and max_price is None:
        return q
    # Effective price: use discount_price when it's set, otherwise price
    effective = func.coalesce(models.Product.discount_price, models.Product.price)
    if min_price is not None:
        q = q.filter(effective >= Decimal(str(min_price)))
    if max_price is not None:
        q = q.filter(effective <= Decimal(str(max_price)))
    return q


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
    from the hits' combined_score distribution."""
    top = hits[0].combined_score
    close = [h for h in hits if (top - h.combined_score) <= CLOSE_SCORE_MARGIN]

    if len(close) >= 2:
        return {
            "results": [_serialize_hit(h, "adaptive") for h in close[:limit]],
            "match_layer": "adaptive",
            "tier": "choose",
        }

    outcome_tier = "found" if top >= 0.55 else "similar"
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

    # Strip numeric tokens and price noise from keyword matching
    query_words = [
        w for w in normalized.split()
        if len(w) >= 3
        and w not in _STOP_WORDS
        and not re.fullmatch(r"[\d,]+(?:\.\d+)?", w)  # skip pure numbers like "400"
    ]

    # ---- Layer 1: EXACT ----
    exact_q = _apply_price_filter(
        _base_query(db, page_id, category)
        .filter(func.lower(models.Product.product_name) == normalized),
        min_price, max_price,
    )
    exact_matches = exact_q.limit(limit).all()
    if exact_matches:
        scored = [(p, 1.0) for p in exact_matches]
        return _resolve_tier(scored, "exact", "found", limit)

    # ---- Layer 1.5: KEYWORD CONTAINS ----
    if query_words:
        from sqlalchemy import or_
        keyword_filters = []
        for word in query_words:
            keyword_filters.append(func.lower(models.Product.product_name).contains(word))
            keyword_filters.append(func.lower(models.Product.category).contains(word))

        keyword_q = _apply_price_filter(
            _base_query(db, page_id, category).filter(or_(*keyword_filters)),
            min_price, max_price,
        )
        keyword_matches = (
            keyword_q
            .order_by(models.Product.stock.desc(), models.Product.price.asc(), models.Product.id)
            .limit(limit)
            .all()
        )
        if keyword_matches:
            scored = [(p, 0.85) for p in keyword_matches]
            return _resolve_tier(scored, "keyword_contains", "found", limit)

    # ---- Layer 2: FUZZY (pg_trgm) ----
    similarity = func.similarity(models.Product.product_name, normalized)
    fuzzy_q = _apply_price_filter(
        _base_query(db, page_id, category)
        .with_entities(models.Product, similarity.label("sim"))
        .filter(similarity > FUZZY_THRESHOLD)
        .order_by(similarity.desc()),
        min_price, max_price,
    )
    fuzzy_matches = fuzzy_q.limit(limit).all()
    if fuzzy_matches:
        scored = [(p, float(sim)) for p, sim in fuzzy_matches]
        return _resolve_tier(scored, "fuzzy", "found", limit)

    # ---- Layer 2.5: FULLTEXT SEARCH on semantic_text ----
    try:
        tsvector = func.to_tsvector("simple", models.Product.semantic_text)
        tsquery = func.plainto_tsquery("simple", normalized)
        fulltext_q = _apply_price_filter(
            _base_query(db, page_id, category).filter(tsvector.op("@@")(tsquery)),
            min_price, max_price,
        )
        fulltext_matches = fulltext_q.limit(limit).all()
        if fulltext_matches:
            scored = [(p, 0.75) for p in fulltext_matches]
            return _resolve_tier(scored, "fulltext", "found", limit)
    except Exception:
        db.rollback()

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
    )

    # Apply price filter to adaptive hits in Python (vectors are pre-ranked)
    if hits and (min_price is not None or max_price is not None):
        def _within_budget(h):
            effective = h.discount_price if h.discount_price else h.price
            if effective is None:
                return True
            v = float(effective)
            if min_price is not None and v < min_price:
                return False
            if max_price is not None and v > max_price:
                return False
            return True
        hits = [h for h in hits if _within_budget(h)]

    if hits:
        return _resolve_multi_vector_hits(hits, limit)

    return {
        "results": [],
        "match_layer": "adaptive",
        "tier": "none",
        "message": "No matching or closely related products found",
    }
