"""Product search: a 4-layer cascade that escalates to a more expensive layer only
when the cheaper one finds nothing.

    Layer 1    EXACT      — case-insensitive product_name equality (no LLM/embedding)
    Layer 2    FUZZY      — pg_trgm trigram similarity on product_name
    Layer 2.5  FULLTEXT   — Postgres full-text search on semantic_text
    Layer 3    ADAPTIVE   — hybrid multi-vector (identity + semantic + full + keyword)
                            via app.services.adaptive.search

All layers are scoped by page_id — Products belong to a Page (a Facebook
shop). A merchant customer with multiple pages gets a separate catalog per
page, so search never leaks products across pages.

Entry point:
    search_products(db, page_id, query, category=None, limit=5) -> dict
"""
from sqlalchemy import func

from app import cache, convo_log, models
from app.services.adaptive import search as adaptive_search
from app.services.adaptive import query_expansion

FUZZY_THRESHOLD = 0.35
SEMANTIC_SIMILAR_THRESHOLD = 0.30
CLOSE_SCORE_MARGIN = 0.1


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

    # Solo top hit: "found" if it's strong, "similar" if it's weak-ish
    outcome_tier = "found" if top >= 0.55 else "similar"
    return {
        "results": [_serialize_hit(hits[0], "adaptive")],
        "match_layer": "adaptive",
        "tier": outcome_tier,
    }


async def search_products(db, page_id, query: str, category: str | None = None, limit: int = 5) -> dict:
    normalized = query.strip().lower()
    # Extract individual meaningful words (≥3 chars) for keyword matching
    query_words = [w for w in normalized.split() if len(w) >= 3 and w not in ("the", "are", "you", "have", "want", "sell", "selling", "looking", "for", "any", "what", "can", "get", "give")]

    # ---- Layer 1: EXACT ----
    exact_matches = (
        _base_query(db, page_id, category)
        .filter(func.lower(models.Product.product_name) == normalized)
        .limit(limit)
        .all()
    )
    if exact_matches:
        scored = [(p, 1.0) for p in exact_matches]
        return _resolve_tier(scored, "exact", "found", limit)

    # ---- Layer 1.5: KEYWORD CONTAINS — catches parent-category queries ----
    # e.g. "tea" matches "White Moonlight Tea", "Herbal Chamomile Tea"
    # e.g. "chair" matches "Gaming Chair", "Office Chair"
    # Uses OR across all query words so "green tea" matches products with either word.
    if query_words:
        from sqlalchemy import or_
        keyword_filters = []
        for word in query_words:
            keyword_filters.append(func.lower(models.Product.product_name).contains(word))
            keyword_filters.append(func.lower(models.Product.category).contains(word))

        keyword_matches = (
            _base_query(db, page_id, category)
            .filter(or_(*keyword_filters))
            .order_by(models.Product.stock.desc(), models.Product.id)
            .limit(limit)
            .all()
        )
        if keyword_matches:
            scored = [(p, 0.85) for p in keyword_matches]
            return _resolve_tier(scored, "keyword_contains", "found", limit)

    # ---- Layer 2: FUZZY (pg_trgm) ----
    similarity = func.similarity(models.Product.product_name, normalized)
    fuzzy_matches = (
        _base_query(db, page_id, category)
        .with_entities(models.Product, similarity.label("sim"))
        .filter(similarity > FUZZY_THRESHOLD)
        .order_by(similarity.desc())
        .limit(limit)
        .all()
    )
    if fuzzy_matches:
        scored = [(p, float(sim)) for p, sim in fuzzy_matches]
        return _resolve_tier(scored, "fuzzy", "found", limit)

    # ---- Layer 2.5: FULLTEXT SEARCH on semantic_text ----
    try:
        q = _base_query(db, page_id, category)
        tsvector = func.to_tsvector("simple", models.Product.semantic_text)
        tsquery = func.plainto_tsquery("simple", normalized)
        fulltext_matches = q.filter(tsvector.op("@@")(tsquery)).limit(limit).all()

        if fulltext_matches:
            scored = [(p, 0.75) for p in fulltext_matches]
            return _resolve_tier(scored, "fulltext", "found", limit)
    except Exception:
        db.rollback()

    # ---- Layer 3: ADAPTIVE HYBRID MULTI-VECTOR ----
    # Cache the query embedding so repeat queries skip the OpenAI call. The
    # cache key includes the category so category-scoped queries don't clash
    # with catalog-wide ones. Expansion itself is also cached (LRU + TTL) so
    # only the first user to search a given phrase pays the expansion cost.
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

    if hits:
        return _resolve_multi_vector_hits(hits, limit)

    return {
        "results": [],
        "match_layer": "adaptive",
        "tier": "none",
        "message": "No matching or closely related products found",
    }
