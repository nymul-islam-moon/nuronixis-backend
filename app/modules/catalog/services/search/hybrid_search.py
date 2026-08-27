"""Parallel keyword + vector product search, merged with Reciprocal Rank Fusion.

Runs behind SEARCH_HYBRID_ENABLED. When on, the cascade calls `run()` after
Layer 1 exact match misses. Two branches execute in parallel:

  Keyword branch  — Layers 1.5 (keyword_contains), 2 (fuzzy), 2.5 (fulltext),
                    2.7 (type_synonyms). Union + dedup, ordered by per-layer
                    priority (exactness first).

  Vector branch   — Layer 3 (multi_vector_search). Same code path the legacy
                    cascade uses for its last-resort layer.

The two ranked lists are merged with RRF at k=60 (Cormack & Bühler default).
Rank-only tier decision keeps this independent of any absolute-score
threshold — those thresholds already work for combined_score in
_resolve_multi_vector_hits, but RRF scores live on a different scale and
would require empirical retuning.

Tier rules (rank-only, easy to reason about):
  found   → the top-1 doc appears rank 1 in BOTH branches (unambiguous winner)
  choose  → ≥2 docs appear in both branches within the top `limit` (options)
  similar → top doc appears in at least one branch (partial match)
  none    → no doc scored above per-branch minimums

The type gate (see cascade.py Sprint A1) is not re-applied here — the vector
branch already saw it upstream when it invoked multi_vector_search. Keyword
hits are trusted (their filters are the type gate).
"""
from __future__ import annotations

import asyncio
from typing import Any

from app import models
from app.core import cache as embedding_cache
from app.core.settings import settings
from app.shared import convo_log
from app.modules.catalog.repositories import product_search_repo
from app.modules.catalog.services.search.adaptive import search as adaptive_search

RRF_K = 60


async def run(
    db,
    page_id,
    query: str,
    category: str | None,
    limit: int,
    min_price: float | None,
    max_price: float | None,
    *,
    query_words: list[str],
    query_nouns: list[str],
    expanded_text: str,
) -> dict:
    """Entry point invoked by cascade.py when SEARCH_HYBRID_ENABLED.

    query_words / query_nouns / expanded_text are passed in because the
    cascade already computed them (also applies the SEARCH_PRE_EXPAND
    fold to query_words). Keeps this module free of duplicate expansion work.
    """
    normalized = query.strip().lower()

    keyword_task = asyncio.to_thread(
        _run_keyword_branch,
        db, page_id, normalized, category, limit,
        min_price, max_price, query_words, query_nouns,
    )
    vector_task = asyncio.to_thread(
        _run_vector_branch,
        db, page_id, query, expanded_text, category, limit, min_price, max_price,
    )

    keyword_hits, vector_hits = await asyncio.gather(keyword_task, vector_task)

    merged = _rrf_merge(keyword_hits, vector_hits, k=RRF_K, limit=limit)
    if not merged:
        return {
            "results": [],
            "match_layer": "hybrid",
            "tier": "none",
            "message": "No matching or closely related products found",
        }

    return _tier_from_ranks(merged, keyword_hits, vector_hits, limit)


# ---------------------------------------------------------------------------
# Keyword branch — reuses the existing per-layer repo helpers, unions results.
# ---------------------------------------------------------------------------

def _run_keyword_branch(
    db, page_id, normalized, category, limit, min_price, max_price,
    query_words, query_nouns,
) -> list[dict]:
    """Return a ranked list of {product, layer} dicts. Order = layer priority.

    Layer priority favors exactness (keyword_contains > fulltext > fuzzy >
    type_synonyms). Rank inside the list drives RRF; we don't try to
    combine scores across sub-layers because each has a different scale."""
    ranked: list[dict] = []
    seen: set = set()

    def _add(product, layer):
        if product.id in seen:
            return
        seen.add(product.id)
        ranked.append({"id": str(product.id), "product": product, "layer": layer})

    # 1.5 — keyword contains (highest signal after exact)
    if query_words:
        for p in product_search_repo.find_keyword_contains(
            db, page_id, query_words, category, min_price, max_price, limit,
        ):
            _add(p, "keyword_contains")

    # 2.5 — full-text on semantic_text
    try:
        for p in product_search_repo.find_fulltext(
            db, page_id, normalized, category, min_price, max_price, limit,
        ):
            _add(p, "fulltext")
    except Exception:  # noqa: BLE001
        db.rollback()

    # 2 — pg_trgm fuzzy on product_name
    for p, _sim in product_search_repo.find_fuzzy(
        db, page_id, normalized, category, min_price, max_price, 0.35, limit,
    ):
        _add(p, "fuzzy")

    # 2.7 — type synonyms (only for short / vague queries; single-noun cap)
    single_word_nouns = [n for n in query_nouns if " " not in n]
    if query_nouns and len(single_word_nouns) <= 2:
        for p in product_search_repo.find_by_type_synonyms(
            db, page_id, query_nouns, category, min_price, max_price, limit,
        ):
            _add(p, "type_synonym")

    return ranked[:max(limit * 3, 15)]


# ---------------------------------------------------------------------------
# Vector branch — thin wrapper around multi_vector_search that also handles
# the query-embedding cache.
# ---------------------------------------------------------------------------

def _run_vector_branch(
    db, page_id, query, expanded_text, category, limit, min_price, max_price,
) -> list[dict]:
    query_vector = embedding_cache.get_cached_embedding(str(page_id), expanded_text, category)
    if query_vector is None:
        query_vector = adaptive_search.embed_query(expanded_text)
        convo_log.record_llm(
            adaptive_search.EMBEDDING_MODEL,
            len(expanded_text.split()),
            0,
            kind="embedding",
        )
        embedding_cache.set_cached_embedding(str(page_id), expanded_text, query_vector, category)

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
    return [{"id": h.product_id, "hit": h, "layer": "adaptive"} for h in hits]


# ---------------------------------------------------------------------------
# RRF merge + tier decision.
# ---------------------------------------------------------------------------

def _rrf_merge(keyword_hits: list[dict], vector_hits: list[dict], *, k: int, limit: int) -> list[dict]:
    """Reciprocal Rank Fusion: rrf(doc) = sum(1 / (k + rank_i)) over lists.

    Docs present in both branches score higher automatically. Docs present
    in only one keep the single 1/(k+rank) term."""
    scores: dict[str, float] = {}
    payloads: dict[str, dict] = {}

    for rank, item in enumerate(keyword_hits):
        _id = item["id"]
        scores[_id] = scores.get(_id, 0.0) + 1.0 / (k + rank + 1)
        payloads.setdefault(_id, {"keyword": item})

    for rank, item in enumerate(vector_hits):
        _id = item["id"]
        scores[_id] = scores.get(_id, 0.0) + 1.0 / (k + rank + 1)
        payloads.setdefault(_id, {})["vector"] = item

    ordered = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    return [
        {"id": _id, "rrf_score": score, "payload": payloads[_id]}
        for _id, score in ordered[:limit * 2]  # over-fetch so tier logic has room
    ]


def _tier_from_ranks(
    merged: list[dict], keyword_hits: list[dict], vector_hits: list[dict], limit: int,
) -> dict:
    """Rank-only tier decision. See module docstring for rules."""
    top_ids = [item["id"] for item in merged[:limit]]

    keyword_top1 = keyword_hits[0]["id"] if keyword_hits else None
    vector_top1 = vector_hits[0]["id"] if vector_hits else None
    keyword_ids = {h["id"] for h in keyword_hits[:limit]}
    vector_ids = {h["id"] for h in vector_hits[:limit]}

    winner = merged[0]

    # found — same doc is rank 1 on both branches (or one branch missing and the
    # remaining branch produces a strong single hit).
    if winner["id"] == keyword_top1 == vector_top1:
        return _shape_result(winner, "found", "hybrid", top_ids, merged)

    # choose — at least 2 docs are present in both keyword and vector top-N
    both_present = [_id for _id in top_ids if _id in keyword_ids and _id in vector_ids]
    if len(both_present) >= 2:
        return _shape_result_multi(merged[:limit], "choose", "hybrid")

    # similar — the winner is present in at least one branch (which is trivially true).
    return _shape_result(winner, "similar", "hybrid", top_ids, merged)


def _shape_result(item: dict, tier: str, layer: str, top_ids: list[str], merged: list[dict]) -> dict:
    """Serialize a single winner in the same shape as cascade.py._serialize."""
    payload = item["payload"]
    serialized = _serialize_payload(payload, layer, item["rrf_score"])
    return {
        "results": [serialized],
        "match_layer": layer,
        "tier": tier,
    }


def _shape_result_multi(items: list[dict], tier: str, layer: str) -> dict:
    return {
        "results": [_serialize_payload(item["payload"], layer, item["rrf_score"]) for item in items],
        "match_layer": layer,
        "tier": tier,
    }


def _serialize_payload(payload: dict, layer: str, rrf_score: float) -> dict:
    """Produce a result dict that matches what cascade.py returns for downstream
    consumers (messenger reply-builders). Prefer vector-branch data when present
    (has score breakdown) and fall back to the keyword-branch Product row."""
    if "vector" in payload:
        h = payload["vector"]["hit"]
        return {
            "id": h.product_id,
            "product_name": h.product_name,
            "category": h.category,
            "price": h.price,
            "discount_price": h.discount_price,
            "stock": h.stock,
            "post_link": h.post_link,
            "relevance_score": rrf_score,
            "match_layer": layer,
            "score_breakdown": {
                "identity": h.score_identity,
                "semantic": h.score_semantic,
                "full": h.score_full,
                "keyword": h.score_keyword,
                "rrf": rrf_score,
            },
            "match_reason": h.match_reason,
        }
    # keyword-branch fallback
    kw_item = payload["keyword"]
    p: models.Product = kw_item["product"]
    return {
        "id": str(p.id),
        "product_name": p.product_name,
        "category": p.category,
        "price": p.price,
        "discount_price": p.discount_price,
        "stock": p.stock,
        "post_link": p.post_link,
        "relevance_score": rrf_score,
        "match_layer": layer,
        "match_reason": f"keyword:{kw_item['layer']}",
    }
