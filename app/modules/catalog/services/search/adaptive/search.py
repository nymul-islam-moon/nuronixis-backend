"""Hybrid multi-vector product search for the adaptive pipeline.

At query time we embed the user query ONCE with the same model used at
ingest time (text-embedding-3-small, 1536 dims) and score every candidate
product on four signals:

    score_identity  — cosine similarity vs vec_identity (name/brand/category)
    score_semantic  — cosine similarity vs vec_semantic (enriched meta)
    score_full      — cosine similarity vs vec_full (raw content)
    score_keyword   — ts_rank_cd fulltext hit on semantic_text (lexical boost)

Combined score:
    combined = W_IDENTITY * score_identity
             + W_SEMANTIC * score_semantic
             + W_FULL     * score_full
             + W_KEYWORD  * score_keyword

Weights are tunable at module top. The keyword score is BOOSTED not
required — a pure semantic hit still wins if it's strong enough.

Filter-aware: passes page_id and optional category down as SQL
predicates so the HNSW index doesn't over-fetch across tenants.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

from app.integrations.openai_client import get_client
from sqlalchemy import text as sql_text

from app.modules.catalog.services.search.adaptive.embedder import EMBEDDING_MODEL

# Score weights — start with these; tune from search analytics.
W_IDENTITY = 0.30
W_SEMANTIC = 0.50
W_FULL = 0.15
W_KEYWORD = 0.05

# Minimum combined score to include a result.
# 0.38 filters cross-category noise (e.g. tea scoring on a chocolate query)
# while keeping legitimate weak matches that should surface as tier=similar.
MIN_COMBINED_SCORE = 0.38

# Per-query HNSW ef_search. Higher = better recall, more CPU. See docs.
HNSW_EF_SEARCH = int(os.getenv("HNSW_EF_SEARCH", "80"))


@dataclass
class SearchHit:
    product_id: str
    product_name: str
    category: str | None
    price: Any
    discount_price: Any
    stock: int | None
    post_link: str | None
    score_identity: float
    score_semantic: float
    score_full: float
    score_keyword: float
    combined_score: float
    product_type_synonyms: list[str] = field(default_factory=list)
    match_reason: str = field(default="")




def embed_query(query: str) -> list[float]:
    """Embed a single query with the same model used at ingest time."""
    response = get_client().embeddings.create(model=EMBEDDING_MODEL, input=[query])
    return response.data[0].embedding


def _pgvector_literal(vec: list[float]) -> str:
    """Format a Python list as a pgvector literal: '[0.1,0.2,...]'.
    Using bind params for the vector is finicky across drivers; a string
    literal is safe because the values are floats we just embedded ourselves."""
    return "[" + ",".join(f"{x:.7f}" for x in vec) + "]"


def multi_vector_search(
    db,
    page_id,
    query: str,
    *,
    category: str | None = None,
    limit: int = 5,
    query_vector: list[float] | None = None,
    min_price: float | None = None,
    max_price: float | None = None,
) -> list[SearchHit]:
    """Score every product in the page's catalog against the query on
    all three vectors + keyword, return the top `limit` by combined score
    that clear MIN_COMBINED_SCORE.

    query_vector: pass in a pre-computed embedding to skip the API call
    (useful when the caller has already cached the vector for this query)."""
    if not query or not query.strip():
        return []

    if query_vector is None:
        query_vector = embed_query(query)

    qvec_literal = _pgvector_literal(query_vector)

    # ef_search only applies to HNSW-indexed columns and must be set per session.
    db.execute(sql_text(f"SET LOCAL hnsw.ef_search = {HNSW_EF_SEARCH}"))

    params: dict[str, Any] = {
        "page_id": str(page_id),
        "query_raw": query,
        # Over-fetch so we can rerank by combined score, not just semantic.
        "fetch_limit": max(limit * 4, 20),
    }
    if category:
        params["category"] = category

    # Build price clause using effective price (discount_price when set, else price).
    # Done in SQL so the LIMIT doesn't silently cut off in-budget products.
    price_clause = ""
    if min_price is not None:
        price_clause += "\n          AND COALESCE(p.discount_price, p.price) >= :min_price"
        params["min_price"] = min_price
    if max_price is not None:
        price_clause += "\n          AND COALESCE(p.discount_price, p.price) <= :max_price"
        params["max_price"] = max_price

    # We COALESCE(1 - dist, 0) so a NULL vector (e.g. vec_full missing on a
    # partial row) doesn't NULL-out the whole combined score.
    sql = f"""
        SELECT
            p.id,
            p.product_name,
            p.category,
            p.price,
            p.discount_price,
            p.stock,
            p.post_link,
            p.product_type_synonyms,
            COALESCE(1 - (p.vec_identity <=> '{qvec_literal}'::vector), 0) AS score_identity,
            COALESCE(1 - (p.vec_semantic <=> '{qvec_literal}'::vector), 0) AS score_semantic,
            COALESCE(1 - (p.vec_full     <=> '{qvec_literal}'::vector), 0) AS score_full,
            COALESCE(
                ts_rank_cd(to_tsvector('simple', COALESCE(p.semantic_text, '')),
                           plainto_tsquery('simple', :query_raw)),
                0
            ) AS score_keyword
        FROM products p
        WHERE p.page_id = :page_id
          AND p.review_status = 'live'
          AND COALESCE(p.availability_state, 'in_stock') <> 'discontinued'
          AND p.vec_semantic IS NOT NULL
          {"AND lower(p.category) = lower(:category)" if category else ""}{price_clause}
        ORDER BY p.vec_semantic <=> '{qvec_literal}'::vector
        LIMIT :fetch_limit
    """

    rows = db.execute(sql_text(sql), params).mappings().all()

    hits: list[SearchHit] = []
    for r in rows:
        s_id = float(r["score_identity"] or 0)
        s_sem = float(r["score_semantic"] or 0)
        s_full = float(r["score_full"] or 0)
        s_kw = float(r["score_keyword"] or 0)
        combined = (
            W_IDENTITY * s_id
            + W_SEMANTIC * s_sem
            + W_FULL * s_full
            + W_KEYWORD * s_kw
        )
        if combined < MIN_COMBINED_SCORE:
            continue

        reason_parts = []
        if s_sem >= 0.5:
            reason_parts.append("semantic")
        if s_id >= 0.5:
            reason_parts.append("identity")
        if s_kw > 0.05:
            reason_parts.append("keyword")
        if s_full >= 0.5:
            reason_parts.append("full")

        hits.append(SearchHit(
            product_id=str(r["id"]),
            product_name=r["product_name"],
            category=r["category"],
            price=r["price"],
            discount_price=r["discount_price"],
            stock=r["stock"],
            post_link=r["post_link"],
            score_identity=s_id,
            score_semantic=s_sem,
            score_full=s_full,
            score_keyword=s_kw,
            combined_score=combined,
            product_type_synonyms=list(r["product_type_synonyms"] or []),
            match_reason="+".join(reason_parts) or "weak",
        ))

    hits.sort(key=lambda h: h.combined_score, reverse=True)
    return hits[:limit]
