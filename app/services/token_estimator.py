"""Estimate tokens and costs for product enrichment BEFORE approval using tiktoken."""
from decimal import Decimal
import logging

logger = logging.getLogger(__name__)

try:
    import tiktoken
    TIKTOKEN_AVAILABLE = True
except ImportError:
    TIKTOKEN_AVAILABLE = False
    logger.warning("tiktoken not installed - using character-based token estimation")


def estimate_product_tokens(product_name: str, category: str, description: str) -> dict:
    """Estimate total tokens and cost (uses tiktoken if available, falls back to char-based).

    Includes:
    - LLM normalization prompt tokens
    - Estimated completion tokens (150 typical for structured JSON output)
    - 3 embeddings tokens (text-embedding-3-small)

    Returns: {
        'estimated_tokens': int,  # Total tokens (input + output)
        'estimated_cost_usd': float,
        'estimated_cost_bdt': float
    }
    """
    if TIKTOKEN_AVAILABLE:
        return _estimate_with_tiktoken(product_name, category, description)
    else:
        return _estimate_with_chars(product_name, category, description)


def _estimate_with_tiktoken(product_name: str, category: str, description: str) -> dict:
    """Use tiktoken for accurate token estimation."""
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

    enrichment_cost_usd = float(Decimal(str((llm_input_tokens * 0.15 + llm_output_tokens * 0.60) / 1_000_000)).quantize(Decimal('0.000001')))
    embeddings_cost_usd = float(Decimal(str((embeddings_tokens * 0.02) / 1_000_000)).quantize(Decimal('0.000001')))

    logger.info(f"[ESTIMATE] Tokens: {total_tokens} | Cost: ${cost_usd} USD / {cost_bdt} BDT")

    return {
        'estimated_tokens': total_tokens,
        'estimated_cost_usd': cost_usd,
        'estimated_cost_bdt': cost_bdt,
        'tokens_breakdown': {
            'enrichment_input': llm_input_tokens,
            'enrichment_output': llm_output_tokens,
            'embeddings': embeddings_tokens
        },
        'cost_breakdown': {
            'enrichment_usd': enrichment_cost_usd,
            'embeddings_usd': embeddings_cost_usd,
            'total_usd': cost_usd
        }
    }


def _estimate_with_chars(product_name: str, category: str, description: str) -> dict:
    """Fallback: estimate tokens using character count (~4 chars = 1 token for gpt-4o).

    Approximation: text typically has 4-5 chars per token in English.
    """
    # Build the prompt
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

    system_msg = "You are a product enrichment AI. Generate multilingual product metadata in valid JSON."
    total_prompt = system_msg + prompt

    # Rough estimate: 1 token per ~4 characters
    llm_input_tokens = max(50, len(total_prompt) // 4)

    # Estimated completion tokens
    llm_output_tokens = 150

    # Estimate embeddings tokens
    embeddings_tokens = 225

    total_tokens = llm_input_tokens + llm_output_tokens + embeddings_tokens

    # Calculate costs
    cost_usd = (
        (llm_input_tokens * 0.15) +
        (llm_output_tokens * 0.60) +
        (embeddings_tokens * 0.02)
    ) / 1_000_000

    cost_usd = float(Decimal(str(cost_usd)).quantize(Decimal('0.000001')))
    cost_bdt = float(Decimal(str(cost_usd * 130)).quantize(Decimal('0.0001')))

    enrichment_cost_usd = float(Decimal(str((llm_input_tokens * 0.15 + llm_output_tokens * 0.60) / 1_000_000)).quantize(Decimal('0.000001')))
    embeddings_cost_usd = float(Decimal(str((embeddings_tokens * 0.02) / 1_000_000)).quantize(Decimal('0.000001')))

    logger.info(f"[ESTIMATE] Tokens: {total_tokens} | Cost: ${cost_usd} USD / {cost_bdt} BDT (char-based)")

    return {
        'estimated_tokens': total_tokens,
        'estimated_cost_usd': cost_usd,
        'estimated_cost_bdt': cost_bdt,
        'tokens_breakdown': {
            'enrichment_input': llm_input_tokens,
            'enrichment_output': llm_output_tokens,
            'embeddings': embeddings_tokens
        },
        'cost_breakdown': {
            'enrichment_usd': enrichment_cost_usd,
            'embeddings_usd': embeddings_cost_usd,
            'total_usd': cost_usd
        }
    }
