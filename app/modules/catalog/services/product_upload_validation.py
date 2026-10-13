"""Validation rules for product uploads with token-based size checking.

Acceptance Criteria:
- REQUIRED fields: product_name, post_link (must have data)
- OPTIONAL fields: category, description, price, discount_price, stock
- CHARACTER LIMITS: Strict per-field limits to prevent oversized LLM inputs
- TOKEN LIMITS: Total input tokens for LLM enrichment must be < 1000 tokens
  (Approx: 1 token ≈ 4 characters, plus ~80 tokens for prompt structure)
- FIELD ACCEPTANCE: Each field must be within char limits to be accepted
- ROW ACCEPTANCE: Row accepted only when all fields are within limits
"""
from typing import List, Dict

# Token estimation: 1 token ≈ 4 characters (OpenAI approximation)
TOKENS_PER_CHAR = 0.25  # 1 char = 0.25 tokens
PROMPT_BASE_TOKENS = 80  # Fixed tokens for prompt structure
MAX_TOTAL_INPUT_TOKENS = 1000  # Max tokens for entire enrichment input

VALIDATION_RULES = {
    "product_name": {
        "required": True,
        "min_length": 1,
        "max_length": 200,  # ~50 tokens max
        "error_message": "❌ Product name too long. Max 200 characters (~50 tokens). Current: {length} chars"
    },
    "post_link": {
        "required": True,
        "min_length": 10,
        "max_length": 2048,
        "type": "url",
        "error_message": "❌ Post link invalid. Must be 10-2048 characters. Current: {length} chars"
    },
    "category": {
        "required": False,
        "min_length": 0,
        "max_length": 100,  # ~25 tokens max
        "error_message": "❌ Category too long. Max 100 characters (~25 tokens). Current: {length} chars"
    },
    "description": {
        "required": False,
        "min_length": 0,
        "max_length": 2500,  # ~625 tokens max - largest field for enrichment
        "error_message": "❌ Description too long. Max 2500 characters (~625 tokens). Current: {length} chars. Please shorten or split into multiple products."
    },
    "price": {
        "required": False,
        "type": "numeric",
        "min_value": 0,
        "max_value": 100000000,
        "error_message": "❌ Price invalid. Must be 0-100,000,000 BDT"
    },
    "discount_price": {
        "required": False,
        "type": "numeric",
        "min_value": 0,
        "error_message": "❌ Discount price invalid. Must be less than regular price"
    },
    "stock": {
        "required": True,  # every product holds a quantity (0 = stock out / preorder)
        "type": "integer",
        "min_value": 0,
        "max_value": 1000000,
        "error_message": "❌ Stock invalid. Must be 0-1,000,000"
    }
}


def _msg(rules: dict, value) -> str:
    """The rule's error message with {length} filled in (some templates carry
    it, e.g. the post-link one, and used to reach users unformatted)."""
    return rules["error_message"].replace("{length}", str(len(str(value).strip())))


def calculate_input_tokens(data: dict) -> tuple[int, Dict[str, int]]:
    """Calculate estimated input tokens for LLM enrichment.

    Returns:
        (total_tokens, field_token_breakdown)

    Token estimation: ~1 token per 4 chars (0.25 tokens/char)
    Prompt structure: ~80 tokens
    """
    field_tokens = {}
    total = PROMPT_BASE_TOKENS

    for field in ["product_name", "category", "description"]:
        value = data.get(field, "")
        if isinstance(value, str):
            chars = len(value.strip())
            tokens = max(1, int(chars * TOKENS_PER_CHAR))  # Min 1 token if field exists
            field_tokens[field] = tokens
            total += tokens

    return total, field_tokens


def validate_product_upload(data: dict) -> tuple[bool, List[Dict]]:
    """Validate product upload data with token-based size checking.

    Acceptance criteria:
    - REQUIRED: product_name, post_link (must have data)
    - OPTIONAL: category, description, price, discount_price, stock
    - Each field must be within character limits
    - Total input tokens must be < 1000 for LLM enrichment
    - If any field exceeds limits, return that specific error

    Returns:
        (is_valid, errors)
        errors = [{field, error}]
    """
    errors = []

    for field, rules in VALIDATION_RULES.items():
        value = data.get(field)
        value_str = str(value).strip() if isinstance(value, str) else str(value) if value is not None else ""

        # Check required
        if rules["required"] and (value is None or (isinstance(value, str) and not value.strip())):
            errors.append({
                "field": field,
                "error": f"❌ {field.replace('_', ' ').title()} is required"
            })
            continue

        if value is None or (isinstance(value, str) and not value.strip()):
            continue

        # Type validation
        if rules.get("type") == "url":
            if not _is_valid_url(str(value)):
                errors.append({
                    "field": field,
                    "error": "❌ Post link must be a full web address starting with https:// (e.g. the Facebook post URL)"
                })
                continue

        if rules.get("type") == "numeric":
            try:
                float(value)
            except (ValueError, TypeError):
                errors.append({
                    "field": field,
                    "error": _msg(rules, value)
                })
                continue

        if rules.get("type") == "integer":
            try:
                int(value)
            except (ValueError, TypeError):
                errors.append({
                    "field": field,
                    "error": _msg(rules, value)
                })
                continue

        # Length validation with character count in error
        if isinstance(value, str):
            char_count = len(value.strip())
            min_len = rules.get("min_length", 0)
            max_len = rules.get("max_length", float("inf"))

            if char_count < min_len and min_len > 0:
                errors.append({
                    "field": field,
                    "error": rules["error_message"].format(length=char_count)
                })
                continue

            if char_count > max_len:
                errors.append({
                    "field": field,
                    "error": rules["error_message"].format(length=char_count)
                })
                continue

        # Value range validation
        if rules.get("type") in ("numeric", "integer"):
            try:
                val = float(value) if rules.get("type") == "numeric" else int(value)
                if val < rules.get("min_value", float("-inf")):
                    errors.append({
                        "field": field,
                        "error": _msg(rules, value)
                    })
                    continue
                if val > rules.get("max_value", float("inf")):
                    errors.append({
                        "field": field,
                        "error": _msg(rules, value)
                    })
                    continue
            except (ValueError, TypeError):
                pass

    # Cross-field validation
    if data.get("discount_price") and data.get("price"):
        try:
            if float(data["discount_price"]) >= float(data["price"]):
                errors.append({
                    "field": "discount_price",
                    "error": "❌ Discount price must be less than regular price"
                })
        except (ValueError, TypeError):
            pass

    # Token limit validation
    total_tokens, field_tokens = calculate_input_tokens(data)
    if total_tokens > MAX_TOTAL_INPUT_TOKENS:
        errors.append({
            "field": "_tokens",
            "error": f"❌ Product data too large! {total_tokens} tokens needed, max {MAX_TOTAL_INPUT_TOKENS}. Please reduce description or product name.",
            "tokens": total_tokens,
            "field_breakdown": field_tokens
        })

    return len(errors) == 0, errors


def _is_valid_url(url: str) -> bool:
    """Simple URL validation."""
    return url.startswith(("http://", "https://")) and len(url) >= 10
