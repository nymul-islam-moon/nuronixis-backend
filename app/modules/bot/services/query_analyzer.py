"""Vocabulary helpers the AI engine reuses from the old query analyzer: the page's business
types, the attribute schemas / vocabularies of those types, and the sensitive-category
rules (health, adult). The analyzer's own LLM call was replaced by the AI decision."""
from __future__ import annotations

from app.modules.catalog.services.attribute_schemas import schemas as _schemas
from app import models


# Sensitive-vertical safety layers applied to the analyzer prompt when the
# page sells one of these verticals. Same list the enrichment prompt uses.
_SENSITIVE_ANALYZER_RULES = {
    "health_medicine": (
        "- HEALTH/MEDICINE: extract symptom_category, form, prescription, age_group. "
        "Never interpret the customer's symptoms into a diagnosis or dosage."
    ),
    "adult_products": (
        "- ADULT PRODUCTS: use clinical terminology only in the rewritten query. "
        "Do NOT expand or embellish descriptive language."
    ),
}


def _resolve_page_verticals(db, page_id) -> list[str]:
    """Return the page's business_types, filtered to schema-known keys.
    Defaults to ['general_mixed'] when the page has none set or unknown types.
    Mirrors _resolve_page_verticals in product_upload_enrichment."""
    known = set(_schemas.known_verticals())
    page = db.query(models.Page).filter(models.Page.id == page_id).first()
    if page is None or page.business_profile is None:
        return ["general_mixed"]
    raw = page.business_profile.business_types or []
    filtered = [v for v in raw if v in known]
    return filtered or ["general_mixed"]


def _empty_attrs() -> dict:
    return {}


def _float_or_none(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _normalize_attrs(raw, allowed_vertical: str | None) -> dict:
    """Coerce LLM output into a clean dict — string leaves, list leaves, int
    leaves are all kept as-is (the repo's schema-driven filter engine decides
    per-key how to apply them). Empty and null leaves are dropped."""
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for k, v in raw.items():
        if v is None or v == "" or v == []:
            continue
        if isinstance(v, list):
            cleaned = [str(x).strip().lower() for x in v if x not in (None, "")]
            if cleaned:
                out[str(k)] = cleaned
        elif isinstance(v, bool):
            out[str(k)] = v
        elif isinstance(v, (int, float)):
            out[str(k)] = v
        elif isinstance(v, str):
            out[str(k)] = v.strip().lower()
    return out


def attribute_prompt_sections(verticals: list[str]) -> tuple[str, str]:
    """(attribute schema text, sensitive-vertical rules text) for a prompt — shared
    by the classic analyzer and the AI decision so both use the same vocabulary."""
    schema_blocks = [f"### vertical: {v}\n{_schemas.describe_for_prompt(v)}" for v in verticals]
    safety_lines = [_SENSITIVE_ANALYZER_RULES[v] for v in _schemas.sensitive_hits(verticals)]
    safety = "\nSensitive-vertical rules:\n" + "\n".join(safety_lines) if safety_lines else ""
    return "\n".join(schema_blocks), safety


def resolve_page_verticals(db, page_id) -> list[str]:
    return _resolve_page_verticals(db, page_id)


def normalize_attrs(raw, allowed_vertical: str | None) -> dict:
    return _normalize_attrs(raw, allowed_vertical)
