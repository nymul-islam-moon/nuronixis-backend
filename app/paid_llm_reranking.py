"""Paid LLM Reranking using OpenAI GPT-4o.

Uses PAID OpenAI GPT-4o to intelligently select between ambiguous candidates
based on enriched product metadata and user query semantics.

STRICT ISOLATION: This module NEVER modifies database records — only scores results.
"""

import os
import json
from typing import Dict, List, Tuple, Any, Optional
from openai import OpenAI


RERANKING_MODEL = "gpt-4o"  # Paid OpenAI model for maximum accuracy

RERANKING_SYSTEM_PROMPT = """You are an expert product ranking specialist for a bilingual (Bengali + English) e-commerce catalog.

Your EXCLUSIVE task is to rank product candidates based on semantic relevance to a user query.

INPUT:
  - user_query: The original search query
  - candidates: Array of product objects with enriched metadata
    Each product has:
    {
      "id": "product_uuid",
      "product_name": "original name",
      "category": "original category",
      "description": "original description",
      "enriched_metadata": {
        "synonyms": [...],
        "english_translations": [...],
        "bengali_translations": [...],
        "banglish_phonetic": [...],
        "category_aliases": [...],
        "keywords": [...],
        "use_cases": [...],
        "language_detected": "bengali|english|banglish|mixed"
      }
    }

OUTPUT: JSON array of object IDs in ranked order (highest relevance first).

RANKING CRITERIA (in priority order):
  1. Exact/near-exact match in product_name or synonyms (any language)
  2. Category match (original or aliases)
  3. Keyword/use-case match from enriched_metadata
  4. Language consistency with query
  5. Description relevance

Return STRICT JSON ONLY: array of product IDs like ["id1", "id2", "id3"]
NO explanations, NO prose, NO markdown fences."""


def _get_openai_client() -> OpenAI:
    """Get OpenAI client configured for paid enterprise tier."""
    return OpenAI(
        api_key=os.getenv("OPEN_AI_API_KEY"),
        organization=os.getenv("OPENAI_ORGANIZATION_ID"),
    )


def _strip_code_fences(text: str) -> str:
    """Remove markdown code fences from LLM response."""
    import re
    text = text.strip()
    match = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
    return match.group(1) if match else text


def rerank_candidates_with_gpt4o(
    query: str,
    candidates: List[Dict[str, Any]],
) -> List[str]:
    """Rerank product candidates using GPT-4o (PAID) based on query relevance.

    Args:
      query: User search query
      candidates: List of product dicts (with enriched_metadata)

    Returns:
      List of product IDs ranked by relevance (highest first)
    """
    if not candidates:
        return []

    if len(candidates) == 1:
        return [candidates[0]["id"]]

    try:
        client = _get_openai_client()

        # Prepare reranking payload
        reranking_payload = {
            "user_query": query,
            "candidates": candidates,
        }

        # Call GPT-4o API (PAID)
        response = client.chat.completions.create(
            model=RERANKING_MODEL,
            messages=[
                {"role": "system", "content": RERANKING_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": f"Rank these {len(candidates)} products: {json.dumps(reranking_payload, default=str)}",
                },
            ],
            temperature=0.2,  # Deterministic ranking
            max_tokens=512,
        )

        # Parse response
        content = response.choices[0].message.content
        ranked_ids = json.loads(_strip_code_fences(content))

        # Validate response
        if not isinstance(ranked_ids, list):
            raise ValueError(f"Expected list, got {type(ranked_ids)}")

        # Filter to only valid IDs (in case LLM returned extra)
        valid_ids = [id for id in ranked_ids if any(c["id"] == id for c in candidates)]

        print(
            f"[RERANKING] GPT-4o ranked {len(candidates)} candidates for query='{query}' "
            f"→ top={valid_ids[0] if valid_ids else 'none'}",
            flush=True
        )

        return valid_ids

    except Exception as e:
        print(f"[RERANKING] GPT-4o reranking failed for query='{query}': {e}, using fallback", flush=True)
        # Fallback: return candidates in original order
        return [c["id"] for c in candidates]


def build_candidate_for_reranking(product: Any) -> Dict[str, Any]:
    """Build a minimal candidate object for GPT-4o reranking.

    Args:
      product: SQLAlchemy Product model instance

    Returns:
      Dict with minimal fields needed for reranking
    """
    return {
        "id": product.id,
        "product_name": product.product_name,
        "category": product.category,
        "description": product.description,
        "enriched_metadata": product.enriched_metadata or {},
    }


def apply_gpt4o_reranking(
    query: str,
    products: List[Any],
) -> List[Tuple[Any, float]]:
    """Apply GPT-4o reranking to ambiguous results.

    Args:
      query: User search query
      products: List of Product objects with current scores

    Returns:
      List of (product, reranking_score) tuples in ranked order
    """
    if not products or len(products) <= 1:
        return [(p, 1.0) for p in products]

    # Build candidates for reranking
    candidates = [build_candidate_for_reranking(p) for p in products]

    # Get reranked order from GPT-4o
    ranked_ids = rerank_candidates_with_gpt4o(query, candidates)

    # Reconstruct products in ranked order
    id_to_product = {p.id: p for p in products}
    reranked = []

    for rank_idx, pid in enumerate(ranked_ids):
        if pid in id_to_product:
            # Assign score based on rank (higher rank = higher score)
            reranking_score = 1.0 - (rank_idx * 0.05)  # 1.0, 0.95, 0.90, ...
            reranked.append((id_to_product[pid], reranking_score))

    # Add any missed products at the end (shouldn't happen with valid LLM)
    for p in products:
        if p.id not in ranked_ids:
            reranked.append((p, 0.5))

    return reranked
