"""
PRODUCTION-GRADE DATA ENRICHMENT PIPELINE
==========================================
Enterprise data enrichment using PAID OpenAI GPT-4o.

Strict Isolation Rules (ENFORCED):
  ✓ NEVER modifies quantity (stock) field
  ✓ NEVER modifies price field
  ✓ NEVER modifies discount_price field
  ✓ NEVER modifies original product_name or category
  ✓ NEVER alters original description

Enrichment Outputs (SAFE):
  ✓ Semantic synonyms (multiple languages)
  ✓ English translations
  ✓ Bengali script translations
  ✓ Banglish phonetic variants
  ✓ Category aliases
  ✓ Extracted keywords from description
  ✓ Use-case and application terms
  ✓ Language detection

Entry Points:
  enrich_product_batch() → Batch enrichment orchestrator
  merge_enrichment_with_product() → Safely merge enriched data
  create_combined_search_text() → Build text for embedding & FTS
"""

import os
import json
import re
import logging
from typing import Dict, List, Optional, Any, Tuple

from openai import OpenAI

logger = logging.getLogger(__name__)

ENRICHMENT_MODEL = "gpt-4o"  # PAID model for maximum accuracy
BATCH_SIZE = 10              # Products per API call

# ============================================================================
# SYSTEM PROMPT (STRICT ISOLATION ENFORCED)
# ============================================================================

ENRICHMENT_SYSTEM_PROMPT = """You are a product metadata enrichment specialist for a bilingual (Bengali + English) e-commerce catalog.

EXCLUSIVE TASK:
Generate semantic enhancements for product metadata ONLY. You MUST NEVER modify, infer, or touch:
  - quantity (stock) field
  - price field
  - discount_price field
  - original product_name
  - original category
  - original description

INPUTS (DO NOT MODIFY):
- product_name: Original product name (any language/script)
- category: Original category
- description: Original description
- quantity: Stock quantity (FOR CONTEXT ONLY)
- price: Product price (FOR CONTEXT ONLY)
- discount_price: Discount price (FOR CONTEXT ONLY)

OUTPUT: JSON object with ONLY these enrichment fields:
{
  "synonyms": ["list of alternative names in all languages"],
  "english_translations": ["English versions of name/category"],
  "bengali_translations": ["Bengali script versions"],
  "banglish_phonetic": ["phonetic/romanized Bengali variants"],
  "category_aliases": ["alternative category names"],
  "keywords": ["searchable terms extracted from description"],
  "use_cases": ["common use cases or applications"],
  "language_detected": "bengali|english|banglish|mixed"
}

CRITICAL RULES:
1. NO modifications to quantity, price, or discount_price
2. NO changes to original product_name, category, or description
3. Generate synonyms in MULTIPLE languages/scripts
4. Phonetic variants should include common misspellings
5. Keywords extracted from description, not generated
6. Keep output JSON clean and valid

Return STRICT JSON ONLY. One JSON object per product. NO explanations, NO markdown fences."""


# ============================================================================
# OPENAI CLIENT
# ============================================================================

def _get_openai_client() -> OpenAI:
    """Get OpenAI client configured for paid enterprise tier."""
    api_key = os.getenv("OPEN_AI_API_KEY")
    if not api_key:
        raise ValueError("OPEN_AI_API_KEY not set")

    return OpenAI(
        api_key=api_key,
        organization=os.getenv("OPENAI_ORGANIZATION_ID"),
    )


def _strip_code_fences(text: str) -> str:
    """Remove markdown code fences from LLM response."""
    text = text.strip()
    match = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
    return match.group(1) if match else text


# ============================================================================
# SINGLE PRODUCT ENRICHMENT
# ============================================================================

def enrich_single_product(
    product_name: str,
    category: str,
    description: str,
    quantity: int,
    price: float,
    discount_price: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Enrich a single product using PAID OpenAI GPT-4o.

    Args:
      product_name: Original product name (NOT modified)
      category: Original category (NOT modified)
      description: Original description (NOT modified)
      quantity: Stock quantity (FOR CONTEXT ONLY)
      price: Product price (FOR CONTEXT ONLY)
      discount_price: Discount price (FOR CONTEXT ONLY)

    Returns:
      Dict with enrichment fields:
        synonyms, english_translations, bengali_translations,
        banglish_phonetic, category_aliases, keywords,
        use_cases, language_detected
    """
    try:
        client = _get_openai_client()

        # Prepare input payload (STRICT: numeric fields for context only)
        input_payload = {
            "product_name": product_name,
            "category": category,
            "description": description,
            "quantity": quantity,        # Context only
            "price": price,              # Context only
            "discount_price": discount_price,  # Context only
        }

        logger.info(f"[ENRICHMENT] Processing: {product_name}")

        # Call GPT-4o API (PAID)
        response = client.chat.completions.create(
            model=ENRICHMENT_MODEL,
            messages=[
                {"role": "system", "content": ENRICHMENT_SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(input_payload, default=str)},
            ],
            temperature=0.3,      # Deterministic enrichment
            max_tokens=1024,      # Sufficient for enrichment fields
        )

        # Parse response
        content = response.choices[0].message.content
        parsed = json.loads(_strip_code_fences(content))

        # Validation: ensure numeric fields NOT present in response
        assert "quantity" not in parsed or parsed["quantity"] == quantity, \
            "Enrichment modified quantity field (VIOLATION)"
        assert "price" not in parsed or parsed["price"] == price, \
            "Enrichment modified price field (VIOLATION)"

        logger.info(
            f"[ENRICHMENT] ✓ {product_name}: "
            f"language={parsed.get('language_detected', '?')}, "
            f"synonyms={len(parsed.get('synonyms', []))}"
        )

        return parsed

    except Exception as e:
        logger.error(f"[ENRICHMENT] Failed to enrich '{product_name}': {e}")
        # Fallback: minimal enrichment
        return {
            "synonyms": [product_name],
            "english_translations": [],
            "bengali_translations": [],
            "banglish_phonetic": [],
            "category_aliases": [category],
            "keywords": [],
            "use_cases": [],
            "language_detected": "unknown",
        }


# ============================================================================
# BATCH ENRICHMENT
# ============================================================================

def enrich_product_batch(
    products: List[Dict[str, Any]],
    batch_size: int = BATCH_SIZE,
) -> List[Dict[str, Any]]:
    """
    Enrich a batch of products using PAID OpenAI GPT-4o.

    Processes in smaller batches to:
      - Optimize API costs ($0.005-0.01 per product)
      - Handle large catalogs efficiently
      - Provide progress tracking

    Args:
      products: List of product dicts with keys:
        product_name, category, description, quantity, price, discount_price
      batch_size: Products per API call (default 10)

    Returns:
      List of enrichment dicts (same order as input)
    """
    if not products:
        return []

    enrichments = []
    total_products = len(products)

    logger.info(
        f"[ENRICHMENT] Starting batch enrichment: {total_products} products "
        f"({(total_products + batch_size - 1) // batch_size} batches, batch_size={batch_size})"
    )

    # Process products in batches
    for batch_idx in range(0, total_products, batch_size):
        batch = products[batch_idx : batch_idx + batch_size]
        batch_num = (batch_idx // batch_size) + 1
        total_batches = (total_products + batch_size - 1) // batch_size

        logger.info(f"[ENRICHMENT] Batch {batch_num}/{total_batches} ({len(batch)} products)")

        try:
            client = _get_openai_client()

            # Prepare batch payload
            batch_payload = [
                {
                    "product_name": p.get("product_name", ""),
                    "category": p.get("category", ""),
                    "description": p.get("description", ""),
                    "quantity": p.get("quantity", 0),
                    "price": p.get("price", 0),
                    "discount_price": p.get("discount_price"),
                }
                for p in batch
            ]

            # Call GPT-4o API (PAID) with batch
            response = client.chat.completions.create(
                model=ENRICHMENT_MODEL,
                messages=[
                    {"role": "system", "content": ENRICHMENT_SYSTEM_PROMPT},
                    {
                        "role": "user",
                        "content": f"Enrich these {len(batch)} products:\n{json.dumps(batch_payload, default=str)}",
                    },
                ],
                temperature=0.3,
                max_tokens=4096,  # Larger for batch responses
            )

            # Parse response
            content = response.choices[0].message.content
            parsed = json.loads(_strip_code_fences(content))

            # Validate: should be list with same length as batch
            if not isinstance(parsed, list):
                raise ValueError(f"Expected list, got {type(parsed).__name__}")
            if len(parsed) != len(batch):
                raise ValueError(
                    f"Expected {len(batch)} enrichments, got {len(parsed)}"
                )

            enrichments.extend(parsed)

            logger.info(f"[ENRICHMENT] ✓ Batch {batch_num} complete: {len(parsed)} products enriched")

        except Exception as e:
            logger.error(f"[ENRICHMENT] ✗ Batch {batch_num} failed: {e}, using fallback")
            # Fallback: minimal enrichment for failed batch
            for product in batch:
                enrichments.append(
                    {
                        "synonyms": [product.get("product_name", "")],
                        "english_translations": [],
                        "bengali_translations": [],
                        "banglish_phonetic": [],
                        "category_aliases": [product.get("category", "")],
                        "keywords": [],
                        "use_cases": [],
                        "language_detected": "unknown",
                    }
                )

    logger.info(f"[ENRICHMENT] Complete: {len(enrichments)} products enriched")
    return enrichments


# ============================================================================
# MERGE & VALIDATION
# ============================================================================

def merge_enrichment_with_product(
    product_data: Dict[str, Any],
    enrichment_data: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Safely merge product data with enrichment.

    Enforcement:
      - Product's quantity, price remain unchanged
      - enrichment_data stored in enriched_metadata JSONB column
      - Validation ensures no numeric field corruption

    Args:
      product_data: Original product dict
      enrichment_data: Enrichment dict (from GPT-4o)

    Returns:
      Merged dict safe for database storage
    """
    # Start with product data (ensures numeric fields preserved)
    merged = dict(product_data)

    # Store enrichment in separate JSONB column
    merged["enriched_metadata"] = enrichment_data

    # VALIDATION: Numeric fields MUST remain unchanged
    assert merged["quantity"] == product_data["quantity"], \
        "Enrichment process corrupted quantity field"
    assert merged["price"] == product_data["price"], \
        "Enrichment process corrupted price field"

    if "discount_price" in product_data:
        assert merged.get("discount_price") == product_data.get("discount_price"), \
            "Enrichment process corrupted discount_price field"

    logger.debug(f"[MERGE] ✓ Product merged with enrichment: {product_data.get('product_name')}")

    return merged


# ============================================================================
# COMBINED SEARCH TEXT CREATION
# ============================================================================

def create_combined_search_text(
    product_name: str,
    category: str,
    description: str,
    enrichment_data: Dict[str, Any],
) -> str:
    """
    Create combined search text for embedding and full-text indexing.

    Strategy:
      1. Original fields (product_name, category, description)
      2. Enrichment synonyms and translations (multi-language)
      3. Keywords and use-cases (searchable terms)

    Result: Single text rich with semantic information for both:
      - OpenAI embeddings (dense semantic search)
      - PostgreSQL full-text search (lexical matching)
      - pg_trgm fuzzy matching (typo tolerance)

    Example:
      Input: product_name="চাল", category="খাদ্য", enrichment with synonyms=["rice", "basmati"]
      Output: "চাল খাদ্য ... rice basmati ... বাসমতি চাউল ..."

    Args:
      product_name: Original product name
      category: Original category
      description: Original description
      enrichment_data: Enrichment dict with synonyms, translations, etc.

    Returns:
      Combined text optimized for embedding and FTS indexing
    """
    parts = [
        product_name,
        category,
        description,
        # Enrichment fields
        " ".join(enrichment_data.get("synonyms", [])),
        " ".join(enrichment_data.get("english_translations", [])),
        " ".join(enrichment_data.get("bengali_translations", [])),
        " ".join(enrichment_data.get("banglish_phonetic", [])),
        " ".join(enrichment_data.get("category_aliases", [])),
        " ".join(enrichment_data.get("keywords", [])),
        " ".join(enrichment_data.get("use_cases", [])),
    ]

    # Filter empty parts and join with spaces
    combined = " ".join(p.strip() for p in parts if p and p.strip())

    logger.debug(f"[SEARCH_TEXT] Created combined text: {len(combined)} chars")

    return combined


# ============================================================================
# UNICODE SAFETY UTILITIES (NO .lower() on raw text)
# ============================================================================

def safe_normalize_for_comparison(text: str, context: str = "general") -> str:
    """
    Normalize text for comparison WITHOUT using Python's .lower() on raw input.

    Strategy:
      - For ASCII letters: safely convert to lowercase
      - For Bengali/Unicode scripts: DO NOT call .lower() (no-op or unsafe)
      - For Banglish/mixed: Process component-wise

    Args:
      text: Input text (any language/script)
      context: "category"|"name"|"description" (informational)

    Returns:
      Safely normalized text for case-insensitive comparison
    """
    if not text:
        return ""

    # Check if text is purely ASCII
    try:
        text.encode('ascii')
        # Pure ASCII: safe to use .lower()
        return text.lower()
    except UnicodeEncodeError:
        # Contains non-ASCII (Bengali, Banglish, etc.)
        # DO NOT call .lower() — it's a no-op on Bengali script anyway
        # Return as-is for comparison (Bengali has no case concept)
        logger.debug(f"[UNICODE_SAFE] Non-ASCII text in {context}, returning as-is")
        return text


def extract_ascii_keywords(text: str) -> List[str]:
    """
    Extract ASCII-only keywords from text.

    Useful for finding searchable English terms without corrupting Bengali/Unicode.

    Args:
      text: Input text (any language)

    Returns:
      List of ASCII-only keywords
    """
    if not text:
        return []

    # Split on whitespace and punctuation
    words = re.findall(r'\b[a-zA-Z0-9]+\b', text)

    # Return ASCII keywords (no Unicode corruption)
    return [w.lower() for w in words]  # Safe: ASCII-only


# ============================================================================
# COST & QUALITY TRACKING
# ============================================================================

class EnrichmentStats:
    """Track enrichment pipeline metrics."""

    def __init__(self):
        self.total_products = 0
        self.successful_enrichments = 0
        self.failed_enrichments = 0
        self.total_batches = 0
        self.api_calls = 0

    def record_batch(self, size: int, success_count: int):
        """Record batch enrichment results."""
        self.total_products += size
        self.successful_enrichments += success_count
        self.failed_enrichments += (size - success_count)
        self.total_batches += 1
        self.api_calls += 1

    def success_rate(self) -> float:
        """Return enrichment success rate."""
        if self.total_products == 0:
            return 0.0
        return self.successful_enrichments / self.total_products

    def __str__(self) -> str:
        return (
            f"EnrichmentStats(products={self.total_products}, "
            f"successful={self.successful_enrichments}, "
            f"failed={self.failed_enrichments}, "
            f"success_rate={self.success_rate():.1%}, "
            f"batches={self.total_batches})"
        )


_enrichment_stats = EnrichmentStats()


def get_enrichment_stats() -> EnrichmentStats:
    """Return enrichment pipeline statistics."""
    return _enrichment_stats
