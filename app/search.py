"""Product search: a 4-layer cascade that escalates to a more expensive layer only
when the cheaper one finds nothing.

    Layer 1    EXACT    — case-insensitive product_name equality (no LLM/embedding)
    Layer 2    FUZZY    — pg_trgm trigram similarity on product_name
    Layer 2.5  FULLTEXT — PostgreSQL full-text search on search_text
    Layer 3    SEMANTIC — OpenAI embedding + pgvector cosine distance
                          (embedding cache checked first; HNSW ef_search widened)

Entry point:
    search_products(db, customer_id, query, category=None, limit=5) -> dict
"""
import os

from openai import OpenAI
from sqlalchemy import func, text

from app import models, ingest, cache, convo_log
from app.ingest import EMBEDDING_MODEL, EMBEDDING_DIM

HNSW_EF_SEARCH = int(os.getenv("HNSW_EF_SEARCH", "100"))

FUZZY_THRESHOLD = 0.35
SEMANTIC_SIMILAR_THRESHOLD = 0.4
CLOSE_SCORE_MARGIN = 0.1


def _get_openai_client() -> OpenAI:
    return OpenAI(api_key=os.getenv("OPEN_AI_API_KEY"))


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


def _base_query(db, customer_id, category: str | None):
    q = db.query(models.Product).filter(models.Product.customer_id == customer_id)
    if category:
        q = q.filter(func.lower(models.Product.category) == category.strip().lower())
    return q


def _resolve_tier(scored: list[tuple], layer: str, found_tier: str, limit: int) -> dict:
    """Given (product, score) pairs already sorted best-first, decide between a
    single clear winner (found_tier) and a disambiguation set (tier="choose"):
    "close" means the 2nd result's score is within CLOSE_SCORE_MARGIN of the
    top score AND there are at least 2 such close-scored results."""
    top_score = scored[0][1]
    close = [(p, s) for p, s in scored if (top_score - s) <= CLOSE_SCORE_MARGIN]

    if len(close) >= 2:
        results = [_serialize(p, s, layer) for p, s in close[:limit]]
        return {"results": results, "match_layer": layer, "tier": "choose"}

    p, s = scored[0]
    return {"results": [_serialize(p, s, layer)], "match_layer": layer, "tier": found_tier}


async def search_products(db, customer_id, query: str, category: str | None = None, limit: int = 5) -> dict:
    normalized = query.strip().lower()

    # Single bare words (e.g. "rice") produce weaker embeddings (~0.32-0.37) than
    # multi-word phrases (~0.44-0.48). Lower threshold to 0.30 for single words
    # to catch valid matches; multi-word queries keep 0.4 for precision.
    is_single_word = ' ' not in normalized
    effective_semantic_threshold = 0.30 if is_single_word else SEMANTIC_SIMILAR_THRESHOLD

    # ---- Layer 1: EXACT ----
    # Product.id is a UUID (not an integer), so a digit-only query can never be
    # a valid id lookup — no id sub-check applies to this schema.
    exact_matches = (
        _base_query(db, customer_id, category)
        .filter(func.lower(models.Product.product_name) == normalized)
        .limit(limit)
        .all()
    )
    if exact_matches:
        scored = [(p, 1.0) for p in exact_matches]
        outcome = _resolve_tier(scored, "exact", "found", limit)
        print(f'[SEARCH] customer={customer_id} query="{query}" layer=exact tier={outcome["tier"]} results={len(outcome["results"])}', flush=True)
        return outcome

    # ---- Layer 2: FUZZY (pg_trgm) ----
    similarity = func.similarity(models.Product.product_name, normalized)
    fuzzy_matches = (
        _base_query(db, customer_id, category)
        .with_entities(models.Product, similarity.label("sim"))
        .filter(similarity > FUZZY_THRESHOLD)
        .order_by(similarity.desc())
        .limit(limit)
        .all()
    )
    if fuzzy_matches:
        scored = [(p, float(sim)) for p, sim in fuzzy_matches]
        outcome = _resolve_tier(scored, "fuzzy", "found", limit)
        print(f'[SEARCH] customer={customer_id} query="{query}" layer=fuzzy tier={outcome["tier"]} results={len(outcome["results"])}', flush=True)
        return outcome

    # ---- Layer 2.5: FULLTEXT SEARCH (keyword matching on search_text) ----
    try:
        q = _base_query(db, customer_id, category)
        # Use the @@ operator directly instead of .match() to avoid double-wrapping
        tsvector = func.to_tsvector('english', models.Product.search_text)
        tsquery = func.plainto_tsquery('english', normalized)
        fulltext_matches = q.filter(tsvector.op('@@')(tsquery)).limit(limit).all()

        if fulltext_matches:
            scored = [(p, 0.75) for p in fulltext_matches]
            outcome = _resolve_tier(scored, "fulltext", "found", limit)
            print(f'[SEARCH] customer={customer_id} query="{query}" layer=fulltext tier={outcome["tier"]} results={len(outcome["results"])}', flush=True)
            return outcome
    except Exception as e:
        print(f'[SEARCH] fulltext search failed for query="{query}": {e}', flush=True)
        db.rollback()  # Reset transaction state so next queries can execute

    # ---- Layer 3: VECTOR SEMANTIC (with query expansion + embedding cache) ----
    expansion = ingest.expand_query(query)
    expanded_text = expansion.get("expanded_text", query)

    query_vector = cache.get_cached_embedding(str(customer_id), expanded_text, category)
    if query_vector is None:
        client = _get_openai_client()
        response = client.embeddings.create(
            model=EMBEDDING_MODEL,
            input=[expanded_text],
            dimensions=EMBEDDING_DIM
        )
        usage = getattr(response, "usage", None)
        if usage is not None:
            convo_log.record_llm(EMBEDDING_MODEL, getattr(usage, "prompt_tokens", 0), 0, kind="embedding")
        query_vector = response.data[0].embedding
        cache.set_cached_embedding(str(customer_id), expanded_text, query_vector, category)
    else:
        print(f"[SEARCH] embedding cache HIT query={query[:50]}", flush=True)

    db.execute(text(f"SET LOCAL hnsw.ef_search = {HNSW_EF_SEARCH}"))
    distance = models.Product.embedding.cosine_distance(query_vector)
    semantic_matches = (
        _base_query(db, customer_id, category)
        .with_entities(models.Product, distance.label("dist"))
        .order_by(distance.asc())
        .limit(limit)
        .all()
    )

    scored = []
    for product, dist in semantic_matches:
        relevance_score = 1 - float(dist)
        if relevance_score >= effective_semantic_threshold:
            scored.append((product, relevance_score))

    if scored:
        outcome = _resolve_tier(scored, "semantic", "similar", limit)
        print(f'[SEARCH] customer={customer_id} query="{query}" layer=semantic tier={outcome["tier"]} results={len(outcome["results"])}', flush=True)
        return outcome

    print(f'[SEARCH] customer={customer_id} query="{query}" layer=semantic tier=none results=0', flush=True)
    return {
        "results": [],
        "match_layer": "semantic",
        "tier": "none",
        "message": "No matching or closely related products found",
    }
