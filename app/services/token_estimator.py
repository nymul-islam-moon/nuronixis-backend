"""Estimate tokens and costs for product enrichment BEFORE approval using tiktoken."""
from decimal import Decimal
import tiktoken
import logging

logger = logging.getLogger(__name__)


def estimate_product_tokens(product_name: str, category: str, description: str) -> dict:
    """Estimate total tokens and cost using tiktoken (gpt-4o-mini encoding).

    Includes:
    - LLM normalization prompt tokens (exact via tiktoken)
    - Estimated completion tokens (150 typical for structured JSON output)
    - 3 embeddings tokens (text-embedding-3-small)

    Returns: {
        'estimated_tokens': int,  # Total tokens (input + output)
        'estimated_cost_usd': float,
        'estimated_cost_bdt': float
    }
    """
    try:
        encoding = tiktoken.encoding_for_model("gpt-4o-mini")
    except:
        encoding = tiktoken.get_encoding("cl100k_base")

    # Build the exact prompt from _normalize()
    prompt = f"""
Enrich this product data with multilingual synonyms and use cases.

Product: {product_name}
Category: {category}
Description: {description}

Generate JSON output:
{{
  "synonyms_bangla": ["নাম1", "নাম2"],
  "synonyms_english": ["name1", "name2"],
  "synonyms_banglish": ["name_banglish1", "name_banglish2"],
  "use_cases": ["use1", "use2"],
  "keywords": ["keyword1", "keyword2"],
  "material": "material if applicable",
  "season": "applicable season"
}}
"""

    # Count exact prompt tokens
    system_msg = "You are a product enrichment AI. Generate multilingual product metadata in valid JSON."
    total_prompt = system_msg + prompt
    llm_input_tokens = len(encoding.encode(total_prompt))

    # Estimated completion tokens (typical JSON response ~150 tokens)
    llm_output_tokens = 150

    # Estimate embeddings tokens (3 embeddings x ~75 tokens each = ~225)
    embeddings_tokens = 225

    total_tokens = llm_input_tokens + llm_output_tokens + embeddings_tokens

    # Calculate costs:
    # - gpt-4o-mini: $0.15/1M input, $0.60/1M output
    # - text-embedding-3-small: $0.02/1M tokens
    cost_usd = (
        (llm_input_tokens * 0.15) +
        (llm_output_tokens * 0.60) +
        (embeddings_tokens * 0.02)
    ) / 1_000_000

    cost_usd = float(Decimal(str(cost_usd)).quantize(Decimal('0.000001')))
    cost_bdt = float(Decimal(str(cost_usd * 130)).quantize(Decimal('0.0001')))

    logger.info(f"Token estimate: {total_tokens} | Cost: ${cost_usd} USD / {cost_bdt} BDT")

    return {
        'estimated_tokens': total_tokens,
        'estimated_cost_usd': cost_usd,
        'estimated_cost_bdt': cost_bdt
    }
