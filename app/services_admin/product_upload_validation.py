"""Validation rules for product uploads. Sparse input is OK — LLM will enrich."""
from typing import List, Dict

VALIDATION_RULES = {
    "product_name": {
        "required": True,
        "min_length": 1,
        "max_length": 255,
        "error_message": "Product name must be 1-255 characters"
    },
    "post_link": {
        "required": True,
        "min_length": 10,
        "max_length": 2048,
        "type": "url",
        "error_message": "Post link must be a valid URL (10-2048 characters)"
    },
    "category": {
        "required": False,
        "min_length": 0,
        "max_length": 100,
        "error_message": "Category must be 0-100 characters"
    },
    "description": {
        "required": False,
        "min_length": 0,
        "max_length": 5000,
        "error_message": "Description must be 0-5000 characters"
    },
    "price": {
        "required": False,
        "type": "numeric",
        "min_value": 0,
        "max_value": 100000000,
        "error_message": "Price must be numeric and between 0-100,000,000 BDT"
    },
    "discount_price": {
        "required": False,
        "type": "numeric",
        "min_value": 0,
        "error_message": "Discount price must be numeric and less than price"
    },
    "stock": {
        "required": False,
        "type": "integer",
        "min_value": 0,
        "max_value": 1000000,
        "error_message": "Stock must be integer 0-1,000,000"
    }
}


def validate_product_upload(data: dict) -> tuple[bool, List[Dict]]:
    """Validate product upload data.

    Returns:
        (is_valid, errors)
        errors = [{field, error_message}]
    """
    errors = []

    for field, rules in VALIDATION_RULES.items():
        value = data.get(field)

        # Check required
        if rules["required"] and (value is None or (isinstance(value, str) and not value.strip())):
            errors.append({
                "field": field,
                "error": rules["error_message"]
            })
            continue

        if value is None or (isinstance(value, str) and not value.strip()):
            continue

        # Type validation
        if rules.get("type") == "url":
            if not _is_valid_url(str(value)):
                errors.append({
                    "field": field,
                    "error": rules["error_message"]
                })
                continue

        if rules.get("type") == "numeric":
            try:
                float(value)
            except (ValueError, TypeError):
                errors.append({
                    "field": field,
                    "error": rules["error_message"]
                })
                continue

        if rules.get("type") == "integer":
            try:
                int(value)
            except (ValueError, TypeError):
                errors.append({
                    "field": field,
                    "error": rules["error_message"]
                })
                continue

        # Length validation
        if isinstance(value, str):
            if len(value) < rules.get("min_length", 0):
                errors.append({
                    "field": field,
                    "error": rules["error_message"]
                })
                continue
            if len(value) > rules.get("max_length", float("inf")):
                errors.append({
                    "field": field,
                    "error": rules["error_message"]
                })
                continue

        # Value range validation
        if rules.get("type") in ("numeric", "integer"):
            try:
                val = float(value) if rules.get("type") == "numeric" else int(value)
                if val < rules.get("min_value", float("-inf")):
                    errors.append({
                        "field": field,
                        "error": rules["error_message"]
                    })
                    continue
                if val > rules.get("max_value", float("inf")):
                    errors.append({
                        "field": field,
                        "error": rules["error_message"]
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
                    "error": "Discount price must be less than regular price"
                })
        except (ValueError, TypeError):
            pass

    return len(errors) == 0, errors


def _is_valid_url(url: str) -> bool:
    """Simple URL validation."""
    return url.startswith(("http://", "https://")) and len(url) >= 10
