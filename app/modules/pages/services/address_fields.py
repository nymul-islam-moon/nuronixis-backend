"""Address field configuration — shared constants and helpers.

Page owners choose which BD address fields to collect during checkout and
which of those are required. The customer-facing form builder and the
form parser both read this config to stay in sync.
"""

# Ordered so display order in the checkout form is deterministic.
ADDRESS_FIELD_KEYS: tuple[str, ...] = (
    "district",
    "upazila",
    "union_area",
    "post_code",
    "street_address",
    "landmark",
)

# Bangla labels used verbatim in the Messenger form. Kept next to the keys
# so the form builder and parser share one source of truth.
ADDRESS_FIELD_LABELS: dict[str, str] = {
    "district": "জেলা",
    "upazila": "উপজেলা",
    "union_area": "এলাকা",
    "post_code": "পোস্ট কোড",
    "street_address": "রোড/বাড়ি",
    "landmark": "ল্যান্ডমার্ক",
}

# Applied to a new BusinessProfile and used as a fallback whenever the
# stored config is empty. Landmark defaults to off — owners opt in.
DEFAULT_ADDRESS_FIELD_CONFIG: list[dict] = [
    {"key": "district",       "enabled": True,  "required": True},
    {"key": "upazila",        "enabled": True,  "required": True},
    {"key": "union_area",     "enabled": True,  "required": False},
    {"key": "post_code",      "enabled": True,  "required": False},
    {"key": "street_address", "enabled": True,  "required": True},
    {"key": "landmark",       "enabled": False, "required": False},
]


def normalize_config(raw: list | None) -> list[dict]:
    """Return a clean, ordered list covering every known key.

    - Unknown keys dropped.
    - Missing keys filled from DEFAULT_ADDRESS_FIELD_CONFIG.
    - `required=True` forces `enabled=True` (invariant enforced silently
      so a bad payload can't leave the DB in a contradictory state).
    """
    by_key = {}
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        key = item.get("key")
        if key not in ADDRESS_FIELD_KEYS:
            continue
        enabled = bool(item.get("enabled", False))
        required = bool(item.get("required", False))
        if required:
            enabled = True
        by_key[key] = {"key": key, "enabled": enabled, "required": required}

    result: list[dict] = []
    for default in DEFAULT_ADDRESS_FIELD_CONFIG:
        result.append(by_key.get(default["key"], dict(default)))
    return result


def validate_config(raw: list) -> list[dict]:
    """Validate + normalize. Raises ValueError if no field is enabled."""
    normalized = normalize_config(raw)
    if not any(item["enabled"] for item in normalized):
        raise ValueError("at least one address field must be enabled")
    return normalized


def enabled_fields(config: list | None) -> list[dict]:
    """Return only the enabled items, in display order, with defaults applied."""
    return [item for item in normalize_config(config) if item["enabled"]]
