"""Row classifier for the adaptive multi-vector pipeline.

Assigns each product row to one of three normalization tiers:

    thin    — sparse row (name only, no description) → needs LLM enrichment
    normal  — well-formed row → straight structured extraction
    heavy   — long-form row → chunk-and-merge, never one-shot

Classification is local and cheap (no LLM). Runs on the same prepared-row
dict that the ingest pipeline hands to the normalizer.

Thresholds are tunable; see the constants at the top. They were picked to
match the input-size profile of the seed fixture (scripts/fixtures/
test_products.csv) but are easy to tighten later.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from app.shared.token_estimator import count_tokens

# Tier thresholds (tokens)
THIN_MAX_TOKENS = 30          # <=  thin
HEAVY_MIN_TOKENS = 600        # >=  heavy
HEAVY_DESCRIPTION_TOKENS = 400  # long description alone forces heavy

# Field-presence signals used to distinguish thin from normal on borderline
# token counts (a 45-token row with only name+price is still thin in spirit).
USEFUL_FIELDS = ("category", "description", "attributes")
MIN_USEFUL_FIELDS_FOR_NORMAL = 2


@dataclass
class Classification:
    tier: str                       # thin | normal | heavy
    tokens_total: int
    tokens_description: int
    useful_field_count: int
    reasons: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "tokens_total": self.tokens_total,
            "tokens_description": self.tokens_description,
            "useful_field_count": self.useful_field_count,
            "reasons": list(self.reasons),
        }


def _row_text_parts(row: dict[str, Any]) -> Iterable[str]:
    for field_name in ("product_name", "category", "description", "post_link"):
        value = row.get(field_name)
        if value:
            yield str(value)
    attributes = row.get("attributes") or {}
    if isinstance(attributes, dict):
        for k, v in attributes.items():
            if v is None:
                continue
            yield f"{k}: {v}"


def _count_useful_fields(row: dict[str, Any]) -> int:
    n = 0
    for name in USEFUL_FIELDS:
        value = row.get(name)
        if not value:
            continue
        if isinstance(value, dict) and not value:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        n += 1
    return n


def classify_row(row: dict[str, Any]) -> Classification:
    """Return a Classification for one prepared product row.

    A prepared row is the same dict shape that ingest.process_upload builds
    before handing to the normalizer: product_name, category, description,
    price, stock, post_link, attributes.
    """
    tokens_total = sum(count_tokens(part) for part in _row_text_parts(row))

    description = row.get("description") or ""
    tokens_description = count_tokens(str(description)) if description else 0

    useful = _count_useful_fields(row)

    reasons: list[str] = []
    tier: str

    if tokens_total >= HEAVY_MIN_TOKENS:
        tier = "heavy"
        reasons.append(f"total tokens {tokens_total} >= {HEAVY_MIN_TOKENS}")
    elif tokens_description >= HEAVY_DESCRIPTION_TOKENS:
        tier = "heavy"
        reasons.append(f"description tokens {tokens_description} >= {HEAVY_DESCRIPTION_TOKENS}")
    elif tokens_total <= THIN_MAX_TOKENS:
        tier = "thin"
        reasons.append(f"total tokens {tokens_total} <= {THIN_MAX_TOKENS}")
    elif useful < MIN_USEFUL_FIELDS_FOR_NORMAL:
        tier = "thin"
        reasons.append(
            f"only {useful} useful fields (need >= {MIN_USEFUL_FIELDS_FOR_NORMAL})"
        )
    else:
        tier = "normal"
        reasons.append(f"total tokens {tokens_total}, {useful} useful fields")

    return Classification(
        tier=tier,
        tokens_total=tokens_total,
        tokens_description=tokens_description,
        useful_field_count=useful,
        reasons=reasons,
    )


def classify_batch(rows: list[dict[str, Any]]) -> list[Classification]:
    return [classify_row(row) for row in rows]
