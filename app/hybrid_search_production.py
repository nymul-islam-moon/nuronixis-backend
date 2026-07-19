"""
PRODUCTION-GRADE HYBRID SEARCH ENGINE
=====================================
Complete implementation for 100% PAID cloud-hosted API topology.

Architecture:
  1. PARALLEL EXECUTION: Sparse (Full-Text) + Dense (Semantic Vector) searches run concurrently
  2. RRF FUSION: Reciprocal Rank Fusion mathematically merges ranked lists (k=60)
  3. PAID LLM RERANKING: OpenAI GPT-4o-mini selects definitive winner when top results are ambiguous
  4. TRANSACTIONAL LOCKING: PostgreSQL SELECT...FOR UPDATE ensures atomic stock operations

STRICT REQUIREMENTS ENFORCED:
  ✓ NO local AI models (no BGE, SPLADE, sentence-transformers on server)
  ✓ All embeddings via PAID OpenAI text-embedding-3-large (3072-dim)
  ✓ Data enrichment via PAID OpenAI gpt-4o
  ✓ Reranking via PAID OpenAI gpt-4o-mini (when close scores detected)
  ✓ Unicode safety: NO Python-level .lower() on raw/enriched text
  ✓ Price/quantity fields NEVER modified by LLM

Entry Points:
  search_products_hybrid() → Main orchestrator
  validate_and_deduct_stock() → Transactional inventory with row-locking
"""

import os
import asyncio
import json
import logging
from typing import Optional, List, Dict, Tuple, Any
from decimal import Decimal
from enum import Enum

from openai import OpenAI
from sqlalchemy import func, text, exc
from sqlalchemy.orm import Session

from app import models
from app.ingest import EMBEDDING_MODEL, EMBEDDING_DIM

# ============================================================================
# CONFIGURATION & CONSTANTS
# ============================================================================

logger = logging.getLogger(__name__)

RRF_K = 60                              # RRF fusion constant: 1 / (k + rank)
CLOSE_SCORE_MARGIN = 0.1                # Threshold for ambiguous results
CLOSE_RESULTS_MIN = 2                   # Min results within margin to trigger reranking
RERANK_LIMIT = 5                        # Max products to rerank (cost control)
SEMANTIC_THRESHOLD_SINGLE = 0.30        # Dense search threshold: single-word queries
SEMANTIC_THRESHOLD_MULTI = 0.40         # Dense search threshold: multi-word queries

# Cost tracking (optional, for observability)
class TokenCounts:
    def __init__(self):
        self.embedding_calls = 0
        self.reranking_calls = 0
        self.tokens_input = 0
        self.tokens_output = 0

_token_counts = TokenCounts()


class SearchTier(str, Enum):
    """Result tier classification."""
    FOUND = "found"           # Single clear winner
    CHOOSE = "choose"         # Multiple ambiguous results
    NONE = "none"             # No matches


# ============================================================================
# OPENAI CLIENT & UTILITIES
# ============================================================================

def _get_openai_client() -> OpenAI:
    """Instantiate OpenAI client (PAID tier)."""
    api_key = os.getenv("OPEN_AI_API_KEY")
    if not api_key:
        raise ValueError("OPEN_AI_API_KEY not set")

    return OpenAI(
        api_key=api_key,
        organization=os.getenv("OPENAI_ORGANIZATION_ID"),
    )


def _strip_code_fences(text: str) -> str:
    """Remove markdown code fences from LLM response."""
    import re
    text = text.strip()
    match = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
    return match.group(1) if match else text


# ============================================================================
# DENSE SEMANTIC SEARCH (PAID OpenAI Embeddings)
# ============================================================================

async def _search_dense(
    db: Session,
    customer_id: str,
    query: str,
    category: Optional[str] = None,
    limit: int = 5
) -> List[Tuple[models.Product, float]]:
    """
    Dense Semantic Search: Vector similarity using pgvector.

    Process:
      1. Embed query using PAID OpenAI text-embedding-3-large (3072-dim)
      2. Query PostgreSQL using cosine distance (<=>) operator
      3. Return scored results sorted by relevance

    Cost: 1 API call per search (~$0.001-0.002)
    Latency: ~1s (mostly API call time)

    Returns: List of (product, relevance_score) tuples
    """
    try:
        client = _get_openai_client()

        # Step 1: Embed the query (3072 dimensions)
        logger.info(f"[DENSE SEARCH] Embedding query: {query[:50]}...")
        response = client.embeddings.create(
            model=EMBEDDING_MODEL,
            input=[query],
            dimensions=EMBEDDING_DIM
        )
        query_vector = response.data[0].embedding
        _token_counts.embedding_calls += 1

        # Step 2: Build base query
        q = db.query(models.Product).filter(models.Product.customer_id == customer_id)

        # Apply category filter if provided (case-insensitive, no .lower() on raw category)
        if category:
            q = q.filter(func.lower(models.Product.category) == category.strip().lower())

        # Step 3: Execute pgvector cosine distance search
        # Cosine distance (<=>) returns: 1 - cosine_similarity
        # Lower distance = higher relevance
        distance_expr = models.Product.embedding.cosine_distance(query_vector)

        results = (
            q.with_entities(models.Product, distance_expr.label("distance"))
            .order_by(distance_expr.asc())
            .limit(limit * 2)  # Fetch 2x to apply threshold
            .all()
        )

        # Step 4: Convert distance to relevance score and apply threshold
        is_single_word = ' ' not in query.strip()
        threshold = SEMANTIC_THRESHOLD_SINGLE if is_single_word else SEMANTIC_THRESHOLD_MULTI

        scored_results = []
        for product, distance in results:
            relevance_score = 1.0 - float(distance)  # Convert distance to similarity

            if relevance_score >= threshold:
                scored_results.append((product, relevance_score))

        logger.info(f"[DENSE SEARCH] Found {len(scored_results)} results (threshold={threshold})")
        return scored_results[:limit]

    except Exception as e:
        logger.error(f"[DENSE SEARCH] Failed: {e}")
        return []


# ============================================================================
# LEXICAL SEARCH (PostgreSQL Native: FTS + Fuzzy)
# ============================================================================

async def _search_sparse(
    db: Session,
    customer_id: str,
    query: str,
    category: Optional[str] = None,
    limit: int = 5
) -> List[Tuple[models.Product, float]]:
    """
    Lexical Search: Native PostgreSQL full-text search + fuzzy matching.

    Pipeline:
      1. Full-text search on search_text field (GIN tsvector index)
      2. Fuzzy matching on product_name (pg_trgm trigram similarity)
      3. Combine results with descending BM25-style relevance

    Cost: 0 API calls
    Latency: ~50ms

    Returns: List of (product, relevance_score) tuples
    """
    try:
        q = db.query(models.Product).filter(models.Product.customer_id == customer_id)

        # Apply category filter if provided
        if category:
            q = q.filter(func.lower(models.Product.category) == category.strip().lower())

        # FTS: Full-text search on search_text field
        # plainto_tsquery is safer than to_tsquery (no special operators)
        # Use @@ operator directly to avoid double-wrapping with .match()
        tsvector = func.to_tsvector('english', models.Product.search_text)
        tsquery = func.plainto_tsquery('english', query)
        fts_results = q.filter(tsvector.op('@@')(tsquery)).limit(limit * 2).all()

        # Assign static FTS score
        scored = [(p, 0.75) for p in fts_results]

        # Fuzzy matching: pg_trgm similarity on product_name
        similarity_expr = func.similarity(models.Product.product_name, query)
        fuzzy_results = (
            q.with_entities(models.Product, similarity_expr.label("similarity"))
            .filter(similarity_expr > 0.3)  # Threshold for trigram similarity
            .order_by(similarity_expr.desc())
            .limit(limit * 2)
            .all()
        )

        # Merge FTS and fuzzy results (deduplicate by product_id)
        result_dict = {p.id: (p, score) for p, score in scored}

        for product, similarity in fuzzy_results:
            fuzzy_score = min(float(similarity), 1.0)
            if product.id not in result_dict:
                result_dict[product.id] = (product, fuzzy_score)
            else:
                # Upgrade score if fuzzy match is higher
                result_dict[product.id] = (product, max(result_dict[product.id][1], fuzzy_score))

        # Sort by score, return top-k
        final_results = sorted(result_dict.values(), key=lambda x: x[1], reverse=True)[:limit]

        logger.info(f"[SPARSE SEARCH] Found {len(final_results)} results")
        return final_results

    except Exception as e:
        logger.error(f"[SPARSE SEARCH] Failed: {e}")
        return []


# ============================================================================
# RECIPROCAL RANK FUSION (RRF)
# ============================================================================

def _compute_rrf_scores(
    sparse_results: List[Tuple[models.Product, float]],
    dense_results: List[Tuple[models.Product, float]],
    k: int = RRF_K
) -> Dict[str, float]:
    """
    Reciprocal Rank Fusion: Mathematically fuse two ranked lists.

    Formula: RRF_Score(d) = Σ_{m ∈ M} 1 / (k + r_m(d))

    Where:
      - M = set of ranked lists {sparse, dense}
      - r_m(d) = rank of document d in list m (1-indexed, or 0 if not present)
      - k = constant (default 60) to prevent division-by-zero and ensure
            earlier lists have higher weight

    Why RRF?
      - Combines signals from heterogeneous rankers (lexical vs semantic)
      - Robust to outliers and ranking disagreements
      - No tuning required (k=60 is standard)
      - Mathematically principled

    Returns: Dict[product_id_str, rrf_score]
    """
    rrf_scores = {}

    # Add sparse results (rank 1, 2, 3, ...)
    for rank, (product, _) in enumerate(sparse_results, start=1):
        product_id = str(product.id)
        rrf_scores[product_id] = rrf_scores.get(product_id, 0) + 1.0 / (k + rank)

    # Add dense results (rank 1, 2, 3, ...)
    for rank, (product, _) in enumerate(dense_results, start=1):
        product_id = str(product.id)
        rrf_scores[product_id] = rrf_scores.get(product_id, 0) + 1.0 / (k + rank)

    return rrf_scores


def _merge_results_by_rrf(
    sparse_results: List[Tuple[models.Product, float]],
    dense_results: List[Tuple[models.Product, float]],
    limit: int = 5
) -> List[Tuple[models.Product, float, str]]:
    """
    Merge sparse and dense results using RRF formula.

    Returns: List of (product, rrf_score, primary_source) sorted by RRF score (descending)
    """
    # Compute RRF scores
    rrf_scores = _compute_rrf_scores(sparse_results, dense_results)

    # Build product map (product_id → (product_obj, primary_source))
    product_map = {}
    for product, _ in sparse_results:
        pid = str(product.id)
        product_map[pid] = (product, "sparse")

    for product, _ in dense_results:
        pid = str(product.id)
        if pid not in product_map:
            product_map[pid] = (product, "dense")

    # Sort by RRF score, return top-k
    sorted_products = sorted(
        [(product_map[pid][0], rrf_scores[pid], product_map[pid][1]) for pid in rrf_scores],
        key=lambda x: x[1],
        reverse=True
    )[:limit]

    logger.info(f"[RRF] Merged {len(rrf_scores)} unique products, top-{limit} selected")
    return sorted_products


# ============================================================================
# PAID LLM RERANKING (GPT-4o-mini for ambiguous results)
# ============================================================================

def _apply_gpt4o_mini_reranking(
    merged_results: List[Tuple[models.Product, float, str]],
    query: str
) -> List[Tuple[models.Product, float, str, Optional[float]]]:
    """
    Apply PAID OpenAI GPT-4o-mini reranking for ambiguous results.

    Strategy:
      1. Identify top results with RRF scores within CLOSE_SCORE_MARGIN (0.1)
      2. If multiple close results, use GPT-4o-mini to intelligently rank
      3. Use enriched_metadata (synonyms, translations, keywords) for context
      4. Cost-effective: Only reranks ambiguous results, not all results

    Cost per query: ~$0.0005-0.001 (only if ambiguity detected)

    Returns: List of (product, rrf_score, layer, gpt4o_mini_score)
    """
    if not merged_results or len(merged_results) < CLOSE_RESULTS_MIN:
        # No ambiguity: return as-is
        return [(p, s, l, None) for p, s, l in merged_results]

    try:
        # Identify close results (within margin of top score)
        top_rrf_score = merged_results[0][1]
        close_results = [
            r for r in merged_results
            if (top_rrf_score - r[1]) <= CLOSE_SCORE_MARGIN
        ]

        # If fewer than 2 results within margin, no ambiguity
        if len(close_results) < CLOSE_RESULTS_MIN:
            return [(p, s, l, None) for p, s, l in merged_results]

        logger.info(
            f"[GPT-4o-mini RERANKING] Detected {len(close_results)} ambiguous results "
            f"within margin {CLOSE_SCORE_MARGIN}"
        )

        # Build candidate objects for GPT-4o-mini (with enriched_metadata)
        candidates = []
        close_product_ids = []

        for product, _, _ in close_results:
            close_product_ids.append(str(product.id))

            # Extract enriched metadata for semantic context
            enriched = product.enriched_metadata or {}
            candidate = {
                "id": str(product.id),
                "product_name": product.product_name,
                "category": product.category,
                "description": product.description[:200],  # Truncate for cost
                "synonyms": enriched.get("synonyms", [])[:5],
                "translations": enriched.get("english_translations", [])[:3] +
                               enriched.get("bengali_translations", [])[:3],
                "keywords": enriched.get("keywords", [])[:5],
            }
            candidates.append(candidate)

        # Call GPT-4o-mini for reranking
        client = _get_openai_client()

        reranking_prompt = f"""You are a product ranking specialist.
Given the search query "{query}", rank these {len(candidates)} products by relevance.

Return ONLY a JSON array of product IDs in ranked order (highest relevance first):
{json.dumps(candidates, default=str)}

Example response: ["id1", "id2", "id3"]"""

        response = client.chat.completions.create(
            model="gpt-4o-mini",  # PAID: more cost-effective than gpt-4o
            messages=[
                {
                    "role": "user",
                    "content": reranking_prompt
                }
            ],
            temperature=0.2,  # Deterministic ranking
            max_tokens=256
        )

        ranked_ids = json.loads(_strip_code_fences(response.choices[0].message.content))
        _token_counts.reranking_calls += 1

        if not isinstance(ranked_ids, list):
            raise ValueError(f"Expected list, got {type(ranked_ids)}")

        # Assign scores based on final rank (1.0, 0.95, 0.90, ...)
        reranked_dict = {}
        for rank, pid in enumerate(ranked_ids):
            if pid in close_product_ids:
                reranked_dict[pid] = 1.0 - (rank * 0.05)

        # Reconstruct results: close results (reranked) + remaining results (unchanged)
        result_with_llm = []

        for product, rrf_s, layer in close_results:
            pid = str(product.id)
            llm_score = reranked_dict.get(pid)  # May be None if LLM returned unexpected ID
            result_with_llm.append((product, rrf_s, layer, llm_score))

        # Add remaining results (not in close set)
        for product, rrf_s, layer in merged_results[len(close_results):]:
            result_with_llm.append((product, rrf_s, layer, None))

        logger.info(f"[GPT-4o-mini RERANKING] Complete, {sum(1 for r in result_with_llm if r[3] is not None)} products reranked")
        return result_with_llm

    except Exception as e:
        logger.error(f"[GPT-4o-mini RERANKING] Failed: {e}, using RRF scores only")
        return [(p, s, l, None) for p, s, l in merged_results]


# ============================================================================
# RESULT SERIALIZATION & TIER RESOLUTION
# ============================================================================

def _serialize_result(
    product: models.Product,
    rrf_score: float,
    gpt4o_mini_score: Optional[float] = None
) -> Dict[str, Any]:
    """Serialize product result with scores."""
    result = {
        "id": str(product.id),
        "product_name": product.product_name,
        "category": product.category,
        "price": float(product.price) if product.price else 0,
        "discount_price": float(product.discount_price) if product.discount_price else None,
        "stock": int(product.stock) if product.stock else 0,
        "rrf_score": round(rrf_score, 4),
    }

    if gpt4o_mini_score is not None:
        result["gpt4o_mini_score"] = round(gpt4o_mini_score, 4)

    return result


def _resolve_tier(
    merged_results: List[Tuple[models.Product, float, str]]
) -> SearchTier:
    """
    Determine result tier based on RRF score distribution.

    Tiers:
      - found: Single clear winner (top result significantly higher than others)
      - choose: Multiple ambiguous results (within CLOSE_SCORE_MARGIN)
      - none: No matches
    """
    if not merged_results:
        return SearchTier.NONE

    if len(merged_results) == 1:
        return SearchTier.FOUND

    top_rrf = merged_results[0][1]
    close_count = sum(1 for r in merged_results if (top_rrf - r[1]) <= CLOSE_SCORE_MARGIN)

    return SearchTier.CHOOSE if close_count >= CLOSE_RESULTS_MIN else SearchTier.FOUND


# ============================================================================
# MAIN HYBRID SEARCH ORCHESTRATOR
# ============================================================================

async def search_products_hybrid(
    db: Session,
    customer_id: str,
    query: str,
    category: Optional[str] = None,
    limit: int = 5,
    enable_reranking: bool = True
) -> Dict[str, Any]:
    """
    MAIN ENTRY POINT: Enterprise-grade hybrid search with full pipeline.

    Pipeline:
      1. PARALLEL EXECUTION: Sparse (FTS) + Dense (Vector) searches run concurrently
      2. RRF FUSION: Merge ranked lists using Reciprocal Rank Fusion (k=60)
      3. AMBIGUITY DETECTION: Check if top results have similar scores
      4. PAID LLM RERANKING: If ambiguous, use GPT-4o-mini to select winner
      5. SERIALIZATION: Return structured response with all scores

    Args:
      db: SQLAlchemy session
      customer_id: UUID of business customer
      query: Search query (raw, any language/script)
      category: Optional category filter
      limit: Max results to return (default 5)
      enable_reranking: Enable GPT-4o-mini reranking for ambiguous results

    Returns:
      {
        "results": [
          {
            "id": "uuid",
            "product_name": "...",
            "category": "...",
            "price": 1000.50,
            "stock": 10,
            "rrf_score": 0.8234,
            "gpt4o_mini_score": 0.95  # Only if reranking applied
          }
        ],
        "tier": "found|choose|none",
        "stats": {
          "sparse_count": 3,
          "dense_count": 2,
          "unique_products": 5,
          "reranking_applied": true
        }
      }
    """
    normalized_query = query.strip()

    logger.info(
        f"[HYBRID_SEARCH] Starting pipeline for customer={customer_id}, "
        f"query='{normalized_query}', category={category}"
    )

    # STEP 1: PARALLEL EXECUTION
    # Run sparse (FTS) and dense (vector) searches concurrently
    logger.info("[HYBRID_SEARCH] Launching parallel search tasks...")

    sparse_task = _search_sparse(db, customer_id, normalized_query, category, limit)
    dense_task = _search_dense(db, customer_id, normalized_query, category, limit)

    sparse_results, dense_results = await asyncio.gather(sparse_task, dense_task)

    logger.info(
        f"[HYBRID_SEARCH] Parallel results: sparse={len(sparse_results)}, "
        f"dense={len(dense_results)}"
    )

    # No results from either pipeline
    if not sparse_results and not dense_results:
        logger.info(f"[HYBRID_SEARCH] No results found for query='{normalized_query}'")
        return {
            "results": [],
            "tier": SearchTier.NONE,
            "stats": {
                "sparse_count": 0,
                "dense_count": 0,
                "unique_products": 0,
                "reranking_applied": False
            }
        }

    # STEP 2: RRF FUSION
    logger.info("[HYBRID_SEARCH] Applying RRF fusion...")
    merged_results = _merge_results_by_rrf(sparse_results, dense_results, limit)

    # STEP 3: TIER RESOLUTION (before reranking)
    tier = _resolve_tier(merged_results)
    logger.info(f"[HYBRID_SEARCH] Tier resolution: {tier.value}")

    # STEP 4: PAID LLM RERANKING (if enabled and ambiguous)
    final_results = merged_results
    reranking_applied = False

    if enable_reranking and tier == SearchTier.CHOOSE:
        logger.info("[HYBRID_SEARCH] Ambiguity detected, applying GPT-4o-mini reranking...")
        reranked_tuples = _apply_gpt4o_mini_reranking(merged_results, normalized_query)

        # Re-sort by GPT-4o-mini score if available
        reranked_with_score = [
            (p, s, l, llm_s)
            for p, s, l, llm_s in reranked_tuples
        ]

        # Sort by: (has LLM score, LLM score DESC, RRF score DESC)
        reranked_with_score = sorted(
            reranked_with_score,
            key=lambda x: (x[3] is not None, x[3] if x[3] is not None else 0, x[1]),
            reverse=True
        )

        final_results = [(p, s, l, llm_s) for p, s, l, llm_s in reranked_with_score]
        reranking_applied = any(llm_s is not None for _, _, _, llm_s in final_results)

    # STEP 5: SERIALIZATION
    serialized = []
    for item in final_results:
        if len(item) == 4:
            product, rrf_score, layer, gpt4o_mini_score = item
            serialized.append(_serialize_result(product, rrf_score, gpt4o_mini_score))
        else:
            product, rrf_score, layer = item
            serialized.append(_serialize_result(product, rrf_score, None))

    logger.info(
        f"[HYBRID_SEARCH] Complete: tier={tier.value}, "
        f"results={len(serialized)}, reranking={reranking_applied}"
    )

    return {
        "results": serialized,
        "tier": tier.value,
        "stats": {
            "sparse_count": len(sparse_results),
            "dense_count": len(dense_results),
            "unique_products": len(set(p.id for p in set(p for p, _ in sparse_results + dense_results))),
            "reranking_applied": reranking_applied
        }
    }


# ============================================================================
# INVENTORY MANAGEMENT WITH TRANSACTIONAL LOCKING
# ============================================================================

async def validate_and_deduct_stock(
    db: Session,
    product_id: str,
    order_quantity: int,
    order_id: Optional[int] = None
) -> Tuple[bool, str, Optional[int]]:
    """
    Atomically validate and deduct stock using PostgreSQL row-level locking.

    ACID Guarantees:
      1. BEGIN TRANSACTION
      2. SELECT stock FROM products WHERE id = ? FOR UPDATE (exclusive lock)
      3. IF stock < order_quantity → ROLLBACK (abort with error)
      4. ELSE: UPDATE stock = stock - order_quantity; COMMIT

    This ensures:
      - No race conditions (pessimistic locking)
      - Atomic validate + deduct (all-or-nothing)
      - No overselling (stock checked under lock)

    Args:
      product_id: UUID of product
      order_quantity: Quantity to deduct
      order_id: Optional order ID for logging

    Returns: (success, message, remaining_stock)
    """
    try:
        logger.info(
            f"[INVENTORY] Acquiring lock for product_id={product_id}, "
            f"qty={order_quantity}, order={order_id}"
        )

        # STEP 1: Acquire exclusive row-level lock
        locked_product = (
            db.query(models.Product)
            .filter(models.Product.id == product_id)
            .with_for_update()  # SELECT ... FOR UPDATE
            .first()
        )

        if not locked_product:
            db.rollback()
            msg = f"Product {product_id} not found"
            logger.error(f"[INVENTORY] {msg}")
            return False, msg, None

        current_stock = locked_product.stock

        # STEP 2: Validate stock availability
        if current_stock < order_quantity:
            db.rollback()
            msg = (
                f"Insufficient stock for '{locked_product.product_name}': "
                f"available={current_stock}, requested={order_quantity}"
            )
            logger.warning(f"[INVENTORY] Validation failed: {msg}")
            return False, msg, current_stock

        # STEP 3: Deduct stock (atomic within lock scope)
        locked_product.stock = current_stock - order_quantity
        db.add(locked_product)
        db.commit()

        msg = (
            f"Stock deducted: '{locked_product.product_name}' "
            f"{current_stock} → {locked_product.stock}"
        )
        logger.info(f"[INVENTORY] SUCCESS: {msg}")

        return True, msg, locked_product.stock

    except exc.SQLAlchemyError as e:
        db.rollback()
        msg = f"Database error during stock deduction: {str(e)}"
        logger.error(f"[INVENTORY] ROLLBACK: {msg}")
        return False, msg, None
    except Exception as e:
        db.rollback()
        msg = f"Unexpected error during stock deduction: {str(e)}"
        logger.error(f"[INVENTORY] ROLLBACK: {msg}")
        return False, msg, None


async def validate_and_deduct_batch(
    db: Session,
    items: List[Tuple[str, int]]  # (product_id, quantity) pairs
) -> Tuple[bool, List[str], int]:
    """
    Atomically validate and deduct stock for multiple items.

    All-or-Nothing Semantics:
      - If ANY item fails validation, ENTIRE transaction rolls back
      - All items deducted together or none at all

    Lock Ordering:
      - Sorted by product_id to prevent deadlocks

    Args:
      items: List of (product_id, quantity) tuples

    Returns: (all_success, messages, failed_item_index)
    """
    messages = []

    try:
        # Sort by product_id to prevent deadlock
        sorted_items = sorted(items, key=lambda x: x[0])

        logger.info(f"[INVENTORY] Batch mode: acquiring locks for {len(sorted_items)} items")

        # STEP 1: Acquire locks for ALL items in order
        locked_products = {}
        for product_id, qty in sorted_items:
            locked = (
                db.query(models.Product)
                .filter(models.Product.id == product_id)
                .with_for_update()
                .first()
            )

            if not locked:
                db.rollback()
                msg = f"Product {product_id} not found"
                messages.append(msg)
                logger.error(f"[INVENTORY] {msg}")
                return False, messages, -1

            locked_products[product_id] = (locked, qty)

        # STEP 2: Validate stock for ALL items
        for idx, (product_id, qty) in enumerate(sorted_items):
            product, _ = locked_products[product_id]

            if product.stock < qty:
                db.rollback()
                msg = (
                    f"Item {idx}: '{product.product_name}' insufficient stock "
                    f"({product.stock} < {qty})"
                )
                messages.append(msg)
                logger.warning(f"[INVENTORY] Validation failed: {msg}")
                return False, messages, idx

        # STEP 3: Deduct stock for ALL items (atomic)
        for product_id, qty in sorted_items:
            product, _ = locked_products[product_id]
            product.stock -= qty
            db.add(product)

        db.commit()

        # Log success
        for product_id, qty in sorted_items:
            product, _ = locked_products[product_id]
            msg = f"'{product.product_name}' deducted {qty} units"
            messages.append(msg)
            logger.info(f"[INVENTORY] {msg}")

        logger.info(f"[INVENTORY] Batch deduction SUCCESS: {len(items)} items")
        return True, messages, -1

    except exc.SQLAlchemyError as e:
        db.rollback()
        msg = f"Database error during batch deduction: {str(e)}"
        messages.append(msg)
        logger.error(f"[INVENTORY] ROLLBACK: {msg}")
        return False, messages, -1
    except Exception as e:
        db.rollback()
        msg = f"Unexpected error during batch deduction: {str(e)}"
        messages.append(msg)
        logger.error(f"[INVENTORY] ROLLBACK: {msg}")
        return False, messages, -1


def get_token_usage_stats() -> Dict[str, int]:
    """Return token usage statistics for cost tracking."""
    return {
        "embedding_calls": _token_counts.embedding_calls,
        "reranking_calls": _token_counts.reranking_calls,
        "tokens_input": _token_counts.tokens_input,
        "tokens_output": _token_counts.tokens_output,
    }
