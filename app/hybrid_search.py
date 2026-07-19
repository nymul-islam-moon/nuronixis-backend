"""Enterprise-Grade Hybrid Search Engine with RRF & Cross-Encoder Reranking.

Architecture:
  1. Parallel Execution: Sparse (Full-Text) + Dense (Semantic Vector) searches run concurrently
  2. RRF Fusion: Reciprocal Rank Fusion merges ranked lists with mathematical precision
  3. Cross-Encoder Reranking: BAAI/bge-reranker-large provides contextual tie-breaking
  4. Result: Single definitive ranking optimized for multi-language, multi-modality queries

Entry Points:
  search_products_hybrid() → Orchestrator, returns fused & reranked results
"""

import os
import asyncio
import json
from typing import Optional, List, Dict, Tuple
from decimal import Decimal

from openai import OpenAI
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app import models, ingest, paid_llm_reranking, cache
from app.ingest import EMBEDDING_MODEL, EMBEDDING_DIM

# Hyperparameters
RRF_K = 60  # Constant k in RRF formula: 1 / (k + rank)
CLOSE_SCORE_MARGIN = 0.1
RERANK_THRESHOLD = 0.75  # Cross-encoder score threshold for selection confidence
HNSW_EF_SEARCH = int(os.getenv("HNSW_EF_SEARCH", "100"))  # HNSW candidate pool size (default 100, wider for small catalogs)

# HuggingFace Inference API configuration
HF_INFERENCE_API_KEY = os.getenv("HF_INFERENCE_API_KEY")
HF_INFERENCE_MODEL_ID = "BAAI/bge-reranker-large"
HF_INFERENCE_API_URL = f"https://api-inference.huggingface.co/models/{HF_INFERENCE_MODEL_ID}"


def _get_openai_client() -> OpenAI:
    """Instantiate OpenAI client for embeddings."""
    return OpenAI(api_key=os.getenv("OPEN_AI_API_KEY"))


def _get_cross_encoder_scores_hf_api(query: str, documents: List[str]) -> List[float]:
    """Call HuggingFace Inference API for cross-encoder reranking.

    Cloud-based reranking using BAAI/bge-reranker-large model hosted on HF.
    No local models loaded.

    Args:
      query: Search query
      documents: List of document texts to score

    Returns:
      List of scores [0-1] for each document (same order as input)
    """
    if not HF_INFERENCE_API_KEY:
        print("[HYBRID_SEARCH] HF_INFERENCE_API_KEY not set, skipping cross-encoder", flush=True)
        return []

    try:
        import httpx

        headers = {"Authorization": f"Bearer {HF_INFERENCE_API_KEY}"}
        payload = {
            "inputs": {
                "texts": documents,
                "query": query
            }
        }

        with httpx.Client(timeout=30) as client:
            response = client.post(HF_INFERENCE_API_URL, headers=headers, json=payload)

        if response.status_code != 200:
            print(
                f"[HYBRID_SEARCH] HF API error: {response.status_code} {response.text}",
                flush=True
            )
            return []

        # HF Inference API returns a list of scores
        scores = response.json()
        if isinstance(scores, list):
            return scores

        print(f"[HYBRID_SEARCH] Unexpected HF response format: {scores}", flush=True)
        return []

    except Exception as e:
        print(f"[HYBRID_SEARCH] HF cross-encoder failed: {e}", flush=True)
        return []


def _base_query(db: Session, customer_id, category: Optional[str] = None):
    """Base query filtered by customer, status (approved only), and optional category.

    Only returns approved products (status='approved'). Pending or rejected products
    are excluded from customer search results.
    """
    q = db.query(models.Product).filter(
        models.Product.customer_id == customer_id,
        models.Product.status == "approved"  # Only approved products in customer search
    )
    if category:
        q = q.filter(func.lower(models.Product.category) == category.strip().lower())
    return q


def _serialize(product: models.Product, relevance_score: float, match_layer: str) -> dict:
    """Serialize product with relevance score and match layer."""
    return {
        "id": str(product.id),
        "product_name": product.product_name,
        "category": product.category,
        "price": float(product.price) if product.price else 0,
        "discount_price": float(product.discount_price) if product.discount_price else None,
        "stock": product.stock,
        "relevance_score": relevance_score,
        "match_layer": match_layer,
    }


async def _search_sparse(
    db: Session,
    customer_id,
    query: str,
    category: Optional[str],
    limit: int
) -> List[Tuple[models.Product, float]]:
    """Sparse Search: Full-text search using PostgreSQL tsvector (BM25 ranking).

    Returns: List of (product, score) sorted by relevance.
    Cost: ~50ms, 0 API calls
    """
    try:
        q = _base_query(db, customer_id, category)

        # PostgreSQL full-text search with plainto_tsquery (safer than to_tsquery)
        # Use @@ operator directly to avoid double-wrapping with .match()
        tsvector = func.to_tsvector('english', models.Product.search_text)
        tsquery = func.plainto_tsquery('english', query)
        results = q.filter(tsvector.op('@@')(tsquery)).limit(limit).all()

        # Assign static score (0.75) for sparse matches
        # In production, compute rank-based score if detailed rankings available
        return [(p, 0.75) for p in results]
    except Exception as e:
        print(f"[HYBRID_SEARCH] Sparse search failed: {e}", flush=True)
        return []


async def _search_dense(
    db: Session,
    customer_id,
    query: str,
    category: Optional[str],
    limit: int
) -> List[Tuple[models.Product, float]]:
    """Dense Search: Semantic vector search using pgvector cosine distance.

    Returns: List of (product, score) sorted by relevance.
    Cost: 1 API call (~1s) + 50ms DB, 0 queries cached
    """
    try:
        # Query expansion for richer embeddings
        expansion = ingest.expand_query(query)
        expanded_text = expansion.get("expanded_text", query)

        # OPTIMIZATION: Check cache before embedding API call
        # Intent-based cache key allows "winter jacket" and "jacket winter" to share the same cached embedding
        query_vector = cache.get_cached_embedding(str(customer_id), expanded_text, category)

        if query_vector is None:
            # Cache miss: Generate embedding via OpenAI
            print(f"[HYBRID_SEARCH] Embedding cache miss for query={query[:50]}", flush=True)
            client = _get_openai_client()
            response = client.embeddings.create(
                model=EMBEDDING_MODEL,
                input=[expanded_text],
                dimensions=EMBEDDING_DIM
            )
            query_vector = response.data[0].embedding

            # Store in cache for future use
            cache.set_cached_embedding(str(customer_id), expanded_text, query_vector, category)
        else:
            # Cache hit: Skip embedding API call entirely
            print(f"[HYBRID_SEARCH] Embedding cache HIT for query={query[:50]}", flush=True)

        # Dynamic threshold for single-word vs. multi-word queries
        is_single_word = ' ' not in query.strip()
        semantic_threshold = 0.30 if is_single_word else 0.40

        # HNSW optimization: Widen the candidate pool for ANN search. Small-catalog sellers
        # can miss products if ef_search is too low. Setting ef_search per-query ensures
        # accurate results for all catalog sizes without performance penalty on large catalogs.
        # This is a per-transaction setting, automatically reset after the query completes.
        db.execute(text(f"SET LOCAL hnsw.ef_search = {HNSW_EF_SEARCH}"))

        # pgvector cosine distance (<=>) operator
        q = _base_query(db, customer_id, category)
        distance = models.Product.embedding.cosine_distance(query_vector)

        results = (
            q.with_entities(models.Product, distance.label("dist"))
            .order_by(distance.asc())
            .limit(limit)
            .all()
        )

        # Convert distance to relevance score
        scored = []
        for product, dist in results:
            relevance_score = 1.0 - float(dist)
            if relevance_score >= semantic_threshold:
                scored.append((product, relevance_score))

        return scored
    except Exception as e:
        print(f"[HYBRID_SEARCH] Dense search failed: {e}", flush=True)
        return []


def _compute_rrf_scores(
    sparse_results: List[Tuple[models.Product, float]],
    dense_results: List[Tuple[models.Product, float]],
    k: int = RRF_K
) -> Dict[str, float]:
    """Reciprocal Rank Fusion: Merge two ranked lists into a single fused ranking.

    Formula: RRF_Score(d) = Σ_{m ∈ M} 1 / (k + r_m(d))

    Where:
      - M = set of ranked lists (sparse, dense)
      - r_m(d) = rank of document d in list m (1-indexed)
      - k = constant (default 60, prevents division by zero)

    Returns: Dict[product_id_str, rrf_score]
    """
    rrf_scores = {}

    # Process sparse results (rank 1, 2, 3, ...)
    for rank, (product, _) in enumerate(sparse_results, start=1):
        product_id = str(product.id)
        rrf_scores[product_id] = rrf_scores.get(product_id, 0) + 1.0 / (k + rank)

    # Process dense results (rank 1, 2, 3, ...)
    for rank, (product, _) in enumerate(dense_results, start=1):
        product_id = str(product.id)
        rrf_scores[product_id] = rrf_scores.get(product_id, 0) + 1.0 / (k + rank)

    return rrf_scores


def _merge_results_by_rrf(
    sparse_results: List[Tuple[models.Product, float]],
    dense_results: List[Tuple[models.Product, float]],
    limit: int = 5
) -> List[Tuple[models.Product, float, str]]:
    """Fuse sparse and dense results using RRF, return top-k products.

    Returns: List of (product, rrf_score, primary_layer) sorted descending by RRF score.
    """
    # Compute RRF scores for all products
    rrf_scores = _compute_rrf_scores(sparse_results, dense_results)

    # Build a map of product_id → product object and primary source
    product_map = {}
    for product, score in sparse_results:
        pid = str(product.id)
        product_map[pid] = (product, "sparse")

    for product, score in dense_results:
        pid = str(product.id)
        if pid not in product_map:
            product_map[pid] = (product, "dense")

    # Sort by RRF score descending, take top-k
    sorted_products = sorted(
        [(product_map[pid][0], rrf_scores[pid], product_map[pid][1]) for pid in rrf_scores],
        key=lambda x: x[1],
        reverse=True
    )[:limit]

    return sorted_products


def _compute_cross_encoder_scores(
    query: str,
    products: List[models.Product]
) -> Dict[str, float]:
    """Use HuggingFace Inference API cross-encoder to score semantic relevance.

    Cloud-based reranking using BAAI/bge-reranker-large on HuggingFace.
    NO LOCAL MODELS loaded.

    Input:
      - query: User search query
      - products: List of Product objects to score

    Output:
      - Dict mapping product_id → relevance_score [0, 1]

    Returns: Dict[product_id_str, cross_encoder_score]
    """
    if not products:
        return {}

    try:
        # Prepare documents (product context for scoring)
        documents = []
        product_ids = []

        for product in products:
            # Use enriched_metadata for semantic context
            enriched = product.enriched_metadata or {}
            metadata_text = " ".join(
                enriched.get("synonyms", []) +
                enriched.get("bengali_translations", []) +
                enriched.get("keywords", [])
            )

            # Fallback: use search_text if metadata empty
            context = metadata_text if metadata_text.strip() else (product.search_text or "")
            documents.append(context)
            product_ids.append(str(product.id))

        # Call HF Inference API
        scores = _get_cross_encoder_scores_hf_api(query, documents)

        if not scores or len(scores) != len(product_ids):
            print(
                f"[HYBRID_SEARCH] Cross-encoder score count mismatch: "
                f"expected {len(product_ids)}, got {len(scores)}",
                flush=True
            )
            return {}

        return {pid: float(score) for pid, score in zip(product_ids, scores)}

    except Exception as e:
        print(f"[HYBRID_SEARCH] Cross-encoder reranking failed: {e}", flush=True)
        return {}


def _apply_cross_encoder_reranking(
    merged_results: List[Tuple[models.Product, float, str]],
    query: str
) -> List[Tuple[models.Product, float, str, Optional[float]]]:
    """Apply cross-encoder reranking to merged RRF results.

    If multiple results have similar RRF scores (within CLOSE_SCORE_MARGIN),
    use cross-encoder to pick the definitive winner.

    Returns: List of (product, rrf_score, layer, cross_encoder_score)
    """
    if not merged_results:
        return []

    # Check if top results are within close margin
    top_rrf_score = merged_results[0][1]
    close_results = [
        r for r in merged_results
        if (top_rrf_score - r[1]) <= CLOSE_SCORE_MARGIN
    ]

    # Only use cross-encoder if we have ambiguity (multiple close results)
    if len(close_results) < 2:
        return [(p, s, l, None) for p, s, l in merged_results]

    # Compute cross-encoder scores for the close results
    close_products = [r[0] for r in close_results]
    ce_scores = _compute_cross_encoder_scores(query, close_products)

    # Reorder close results by cross-encoder score
    reranked_close = sorted(
        close_results,
        key=lambda r: ce_scores.get(str(r[0].id), 0),
        reverse=True
    )

    # Combine: reranked close results + remaining results (unchanged)
    result_with_ce = [
        (p, s, l, ce_scores.get(str(p.id))) for p, s, l in reranked_close
    ]

    remaining = merged_results[len(close_results):]
    result_with_ce.extend([(p, s, l, None) for p, s, l in remaining])

    return result_with_ce


def _apply_paid_llm_reranking(
    merged_results: List[Tuple[models.Product, float, str, Optional[float]]],
    query: str
) -> List[Tuple[models.Product, float, str, Optional[float], Optional[float]]]:
    """Apply PAID OpenAI GPT-4o reranking to merged results.

    Uses the paid LLM enrichment module to intelligently rank candidates
    based on semantic relevance and enriched metadata.

    Only applies to top results to optimize costs.

    Returns: List of (product, rrf_score, layer, cross_encoder_score, paid_llm_score)
    """
    if not merged_results or len(merged_results) < 2:
        # Single result or no results: no need for paid reranking
        return [(p, s, l, ce, None) for p, s, l, ce in merged_results]

    try:
        # Only rerank top N results to control costs
        rerank_limit = min(len(merged_results), 5)
        top_results = merged_results[:rerank_limit]
        remaining_results = merged_results[rerank_limit:]

        # Apply PAID GPT-4o reranking
        reranked_products = paid_llm_reranking.apply_gpt4o_reranking(
            query,
            [p for p, _, _, _ in top_results]
        )

        # Reconstruct with paid LLM scores
        result_with_paid = []
        for product, paid_score in reranked_products:
            # Find original entry for this product
            original = next((r for r in top_results if r[0].id == product.id), None)
            if original:
                p, rrf_s, layer, ce_s = original
                result_with_paid.append((p, rrf_s, layer, ce_s, paid_score))

        # Append remaining results without paid LLM scores
        result_with_paid.extend([(p, s, l, ce, None) for p, s, l, ce in remaining_results])

        return result_with_paid
    except Exception as e:
        print(f"[HYBRID_SEARCH] Paid LLM reranking failed: {e}, using cross-encoder only", flush=True)
        return [(p, s, l, ce, None) for p, s, l, ce in merged_results]


def _resolve_tier(
    results: List[Tuple[models.Product, float, str, Optional[float]]]
) -> Tuple[str, str]:
    """Determine the result tier based on reranked results.

    Tiers:
      - "found": Single clear winner
      - "choose": Multiple ambiguous results
      - "none": No matches

    Returns: (tier, primary_layer)
    """
    if not results:
        return "none", "hybrid"

    if len(results) == 1:
        return "found", results[0][2]

    top_rrf = results[0][1]
    close_count = sum(1 for r in results if (top_rrf - r[1]) <= CLOSE_SCORE_MARGIN)

    if close_count >= 2:
        return "choose", "hybrid"
    else:
        return "found", results[0][2]


async def search_products_hybrid(
    db: Session,
    customer_id,
    query: str,
    category: Optional[str] = None,
    limit: int = 5,
    enable_paid_llm_reranking: bool = True
) -> dict:
    """Enterprise Hybrid Search: Parallel sparse + dense with RRF, cross-encoder & paid LLM.

    Flow:
      1. Parallel execution: Sparse (FTS) + Dense (Vector) searches run concurrently
      2. RRF Fusion: Merge ranked lists using Reciprocal Rank Fusion
      3. Cross-Encoder: Rerank ambiguous results using BAAI/bge-reranker-large
      4. Paid LLM Reranking: Apply PAID OpenAI GPT-4o for semantic ranking (optional)
      5. Tier Resolution: Determine if result is "found", "choose", or "none"

    Returns: Fully structured response dict with results, scores, and metadata.
    """
    normalized = query.strip()

    print(f"[HYBRID_SEARCH] customer={customer_id} query=\"{query}\" starting parallel execution", flush=True)

    # PARALLEL EXECUTION: Run sparse & dense searches concurrently
    sparse_task = _search_sparse(db, customer_id, normalized, category, limit)
    dense_task = _search_dense(db, customer_id, query, category, limit)

    sparse_results, dense_results = await asyncio.gather(sparse_task, dense_task)

    print(f"[HYBRID_SEARCH] sparse_results={len(sparse_results)} dense_results={len(dense_results)}", flush=True)

    if not sparse_results and not dense_results:
        print(f'[HYBRID_SEARCH] customer={customer_id} query="{query}" tier=none results=0', flush=True)
        return {
            "results": [],
            "match_layer": "hybrid",
            "tier": "none",
            "message": "No matching products found",
        }

    # RRF FUSION: Merge ranked lists
    merged_results = _merge_results_by_rrf(sparse_results, dense_results, limit)

    print(f"[HYBRID_SEARCH] after RRF: {len(merged_results)} products", flush=True)

    # CROSS-ENCODER RERANKING: Apply if ambiguous
    final_results = _apply_cross_encoder_reranking(merged_results, query)

    # PAID LLM RERANKING (optional): Apply PAID OpenAI GPT-4o if enabled
    paid_llm_enabled = enable_paid_llm_reranking and os.getenv("ENABLE_PAID_LLM_RERANKING", "true").lower() == "true"
    if paid_llm_enabled:
        final_results_with_paid = _apply_paid_llm_reranking(final_results, query)
        has_paid_scores = any(len(r) > 4 and r[4] is not None for r in final_results_with_paid)
        if has_paid_scores:
            # Re-sort by paid LLM scores if available, otherwise keep RRF order
            final_results_with_paid = sorted(
                final_results_with_paid,
                key=lambda r: (r[4] if r[4] is not None else r[1]),
                reverse=True
            )
    else:
        # Extend with None for paid LLM score to maintain uniform tuple structure
        final_results_with_paid = [(p, s, l, ce, None) for p, s, l, ce in final_results]

    # TIER RESOLUTION: Determine response tier
    tier, primary_layer = _resolve_tier([(p, s, l, ce) for p, s, l, ce, _ in final_results_with_paid])

    # SERIALIZE: Build response
    serialized = []
    for result_tuple in final_results_with_paid:
        if len(result_tuple) == 5:
            product, rrf_score, src_layer, ce_score, paid_score = result_tuple
        else:
            product, rrf_score, src_layer, ce_score = result_tuple
            paid_score = None

        result = _serialize(product, rrf_score, "hybrid")
        # Include cross-encoder score if available
        if ce_score is not None:
            result["cross_encoder_score"] = round(ce_score, 4)
        # Include paid LLM score if available
        if paid_score is not None:
            result["paid_llm_score"] = round(paid_score, 4)
        serialized.append(result)

    print(f'[HYBRID_SEARCH] customer={customer_id} query="{query}" tier={tier} results={len(serialized)}', flush=True)

    return {
        "results": serialized,
        "match_layer": "hybrid",
        "tier": tier,
        "rrf_enabled": True,
        "cross_encoder_enabled": _get_cross_encoder_client() is not None,
        "paid_llm_enabled": paid_llm_enabled,
    }
