"""Query-time script detection + variants for the product search cascade.

Products in this catalog are always uploaded in English. Customers write in
English, Bangla (Bengali script), or Banglish (romanized Bangla). Layer 1's
exact-match path needs to know:
  - a canonical `en_form` to compare against `product_name` (always English)
    and the LLM-generated `enriched_metadata->>'name_banglish'`
  - the original `bn_form` (when the query is in Bangla script) to compare
    against the LLM-generated `enriched_metadata->>'name_bn'`

Kept small and dependency-free: no LLM, no external library, just a Unicode
range check.
"""
from __future__ import annotations

from dataclasses import dataclass

# Bengali script Unicode block (U+0980–U+09FF).
_BENGALI_RANGE_START = 0x0980
_BENGALI_RANGE_END = 0x09FF


@dataclass
class QueryVariants:
    raw: str
    en_form: str            # lowercased, stripped — always populated
    bn_form: str | None     # original Bangla-script text if detected, else None


def has_bangla_script(text: str) -> bool:
    """True when at least one character falls in the Bengali Unicode block."""
    return any(_BENGALI_RANGE_START <= ord(c) <= _BENGALI_RANGE_END for c in text or "")


def detect_script(text: str) -> str:
    """Return "bangla" when Bengali codepoints dominate, else "english_or_banglish".

    Banglish and English can't be reliably distinguished by script — both are
    ASCII. The distinction only matters for downstream matching (via
    name_banglish), which the caller handles by trying both forms."""
    if not text:
        return "english_or_banglish"
    bengali_chars = sum(1 for c in text if _BENGALI_RANGE_START <= ord(c) <= _BENGALI_RANGE_END)
    latin_alpha = sum(1 for c in text if c.isascii() and c.isalpha())
    if bengali_chars > 0 and bengali_chars >= latin_alpha:
        return "bangla"
    return "english_or_banglish"


def normalize_query_variants(text: str) -> QueryVariants:
    """One-shot: return every form Layer 1 needs to try in the DB layer."""
    raw = text or ""
    en_form = raw.strip().lower()
    bn_form = raw.strip() if detect_script(raw) == "bangla" else None
    return QueryVariants(raw=raw, en_form=en_form, bn_form=bn_form)
