"""Per-business-type attribute schema registry.

Loads `backend/config/product_attribute_schemas.json` (single source of truth,
one entry per BusinessProfile.business_types key) and exposes helpers for the
three call sites that consume the schemas:

  1. product_upload_enrichment  — builds a per-vertical enrichment prompt.
  2. query_analyzer             — builds a per-page analyzer prompt (union of
                                    the page's business_types' schemas).
  3. product_search_repo        — schema-driven SQL operator selection in
                                    find_by_attributes.

Design notes:
- Schemas are JSON, not code, so vocab tuning does not require a code review.
- Attribute type meanings: array_any (JSONB ?|), array_all (JSONB ?&),
  exact (->>= equality), range_int (int comparison), bool (->> = 'true'/'false').
- `general_mixed` uses empty vocab arrays — the LLM emits open-ended tokens.
- Sensitive verticals (health_medicine, adult_products) are flagged in
  `_meta.sensitive_verticals`; enrichment/analyzer prompts layer extra
  safety rules for them but use the same code path.
"""
from __future__ import annotations

import json
from pathlib import Path


_CONFIG_PATH: Path = (
    Path(__file__).resolve().parent.parent.parent.parent.parent
    / "config"
    / "product_attribute_schemas.json"
)


class SchemaRegistry:
    """Loads once at import; immutable at runtime."""

    def __init__(self, path: Path):
        raw = json.loads(path.read_text(encoding="utf-8"))
        self._meta = raw.pop("_meta", {})
        self._schemas: dict[str, dict] = raw
        self._sensitive = set(self._meta.get("sensitive_verticals") or [])

    # ---- lookup ----

    def known_verticals(self) -> list[str]:
        return sorted(self._schemas.keys())

    def get(self, vertical: str) -> dict:
        """Return the schema for a single vertical, or the general_mixed
        fallback if the key is unknown."""
        return self._schemas.get(vertical) or self._schemas["general_mixed"]

    def union(self, verticals: list[str]) -> dict[str, dict]:
        """Return a mapping {attribute_key: schema_entry} across ALL listed
        verticals. When two verticals define the same attribute key (e.g.,
        both grocery and food_beverage define `taste`), the FIRST vertical's
        definition wins — enrichment prompts avoid this by working on ONE
        vertical at a time; the analyzer surfaces the merged view."""
        merged: dict[str, dict] = {}
        for v in verticals or []:
            for key, spec in self.get(v).items():
                if key not in merged:
                    merged[key] = spec
        return merged

    def is_sensitive(self, vertical: str) -> bool:
        return vertical in self._sensitive

    def sensitive_hits(self, verticals: list[str]) -> list[str]:
        return [v for v in (verticals or []) if v in self._sensitive]

    # ---- inspection helpers used by the analyzer's prompt builder ----

    def describe_for_prompt(self, vertical: str) -> str:
        """One-line-per-attribute human-readable description for LLM prompts."""
        lines = []
        for key, spec in self.get(vertical).items():
            t = spec.get("type", "?")
            if t in ("array_any", "array_all", "exact"):
                vocab = spec.get("vocab") or []
                vocab_txt = ", ".join(vocab) if vocab else "(open vocabulary — the LLM decides)"
                lines.append(f"  - {key} ({t}): {vocab_txt}")
            elif t == "range_int":
                lines.append(f"  - {key} ({t}): integer {spec.get('min', 0)} to {spec.get('max', 100)}")
            elif t == "bool":
                lines.append(f"  - {key} ({t}): true or false")
            else:
                lines.append(f"  - {key} ({t})")
        return "\n".join(lines) if lines else "  (no attributes for this vertical)"


schemas = SchemaRegistry(_CONFIG_PATH)
