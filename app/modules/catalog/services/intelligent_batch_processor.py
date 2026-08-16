"""Intelligent batch processor for LLM enrichment + embedding operations.

Dynamically adjusts batch size based on token consumption to avoid:
- Token limit exceeded errors
- Breaking products (incomplete enrichment/embedding)
- Wasting API quota
"""
import logging
from app.modules.catalog.services.token_estimator import estimate_product_tokens

logger = logging.getLogger(__name__)

# Start conservative; increase if batch succeeds
INITIAL_BATCH_SIZE = 3
MIN_BATCH_SIZE = 1
MAX_BATCH_SIZE = 15

# Token limits (safety margin)
GPT_TOKEN_LIMIT = 120000  # gpt-4o-mini has 128k context, leave margin
EMBEDDING_TOKEN_LIMIT = 2000000  # text-embedding-3-small is generous

# Track adaptive sizing
batch_size_state = {
    "current_size": INITIAL_BATCH_SIZE,
    "consecutive_successes": 0,
    "consecutive_failures": 0,
}


def estimate_batch_tokens(products: list) -> dict:
    """Calculate total tokens for a batch of products.

    Returns: {
        "total_tokens": int,
        "llm_input_tokens": int,
        "llm_output_tokens": int,
        "embedding_tokens": int,
        "products_tokens": [
            {"product_id": "...", "name": "...", "tokens": ...},
            ...
        ]
    }
    """
    products_tokens = []
    llm_input = 0
    llm_output = 0
    embedding = 0

    for product in products:
        est = estimate_product_tokens(
            product.get("product_name", ""),
            product.get("category", ""),
            product.get("description", "")
        )
        breakdown = est.get("tokens_breakdown", {})
        products_tokens.append({
            "product_id": str(product.get("id", "")),
            "product_name": product.get("product_name", ""),
            "tokens": est.get("estimated_tokens", 0)
        })
        llm_input += breakdown.get("enrichment_input", 0)
        llm_output += breakdown.get("enrichment_output", 0)
        embedding += breakdown.get("embeddings", 0)

    total_tokens = llm_input + llm_output + embedding

    return {
        "total_tokens": total_tokens,
        "llm_input_tokens": llm_input,
        "llm_output_tokens": llm_output,
        "embedding_tokens": embedding,
        "products_tokens": products_tokens
    }


def get_optimal_batch_size(product_batch: list) -> int:
    """Calculate optimal batch size to stay within token limits.

    Strategy:
    1. Estimate tokens for the first product
    2. Multiply by batch size to project total
    3. Ensure we stay safely under limits
    """
    if not product_batch:
        return 1

    # Estimate first product's token cost
    first_product = product_batch[0]
    first_est = estimate_product_tokens(
        first_product.get("product_name", ""),
        first_product.get("category", ""),
        first_product.get("description", "")
    )
    first_tokens = first_est.get("estimated_tokens", 500)  # Default estimate

    # Conservative projection: how many can we fit?
    # Use GPT limit as the bottleneck (more restrictive)
    safe_count = GPT_TOKEN_LIMIT // max(first_tokens, 1)
    optimal_size = max(MIN_BATCH_SIZE, min(safe_count, MAX_BATCH_SIZE))

    logger.info(f"[BATCH] First product ~{first_tokens} tokens; optimal batch size: {optimal_size}")
    return optimal_size


def record_batch_success():
    """Called after successful batch processing. May increase batch size."""
    batch_size_state["consecutive_successes"] += 1
    batch_size_state["consecutive_failures"] = 0

    if batch_size_state["consecutive_successes"] >= 2:
        new_size = min(batch_size_state["current_size"] + 1, MAX_BATCH_SIZE)
        if new_size != batch_size_state["current_size"]:
            logger.info(f"[BATCH] Increasing size to {new_size} (2 consecutive successes)")
            batch_size_state["current_size"] = new_size
        batch_size_state["consecutive_successes"] = 0


def record_batch_failure():
    """Called after batch processing failure. Decrease batch size."""
    batch_size_state["consecutive_failures"] += 1
    batch_size_state["consecutive_successes"] = 0

    new_size = max(batch_size_state["current_size"] - 1, MIN_BATCH_SIZE)
    if new_size != batch_size_state["current_size"]:
        logger.warning(f"[BATCH] Decreasing size to {new_size} after failure")
        batch_size_state["current_size"] = new_size


def split_into_optimal_batches(uploads: list) -> list:
    """Split uploads into batches optimized for LLM token constraints.

    Returns list of batches: [[upload1, upload2, ...], [uploadN, ...], ...]
    """
    if not uploads:
        return []

    # Convert uploads to dicts if needed (for token estimation)
    products = []
    for u in uploads:
        products.append({
            "id": str(u.id) if hasattr(u, 'id') else u.get("id"),
            "product_name": u.product_name if hasattr(u, 'product_name') else u.get("product_name", ""),
            "category": u.category if hasattr(u, 'category') else u.get("category", ""),
            "description": u.description if hasattr(u, 'description') else u.get("description", ""),
        })

    optimal_size = get_optimal_batch_size(products)
    batches = []

    for i in range(0, len(products), optimal_size):
        batch = uploads[i:i + optimal_size]
        batches.append(batch)

    logger.info(f"[BATCH] Split {len(uploads)} uploads into {len(batches)} batches (size {optimal_size})")
    return batches


def get_current_batch_size() -> int:
    """Get the current adaptive batch size."""
    return batch_size_state["current_size"]
