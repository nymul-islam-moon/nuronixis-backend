"""The product profile: what a product IS, filled by the enrichment AI for any product a shop uploads.

Nothing here knows any product, brand or shop. The AI reads the product (name, category, description,
options) and the shop's existing kinds and groups, and returns:

    kind            what it is, narrow, in English ("green tea", "toilet cleaner", "rice")
    kind_bn         the same in Bengali script            ("গ্রিন টি", "টয়লেট ক্লিনার", "চাল")
    kind_banglish   the same in romanized Bangla          ("green cha", "toilet cleaner", "chal")
    parent_kind     one level up                          ("tea", "cleaner", "grain")
    group           the big family the shop's customers think in ("drinks", "cleaning", "food")
    brand           the brand, when the name or data shows one
    food_state      one of FOOD_STATES — for "anything to eat" / "something to drink"
    meals           any of MEALS — for "breakfast" / "snacks"
    uses            short phrases of what it is used for ("toilet", "floor", "dishes", "hair")
    search_terms    8-20 short words a customer may type, in English, Bangla and Banglish

The shop's existing kinds and groups are given to the AI so products of the same kind share one spelling:
the taxonomy grows with the catalog instead of being written in code.
"""
from __future__ import annotations

import json
import re

FOOD_STATES = ("ready_to_eat", "needs_cooking", "ingredient", "drink", "not_food")
MEALS = ("breakfast", "lunch", "dinner", "snack")
MAX_TERMS = 20


class ProfileError(ValueError):
    """The AI's answer has no usable profile: the enrichment fails and is retried."""


def _norm(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


def _list(value, limit: int) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for v in value:
        s = _norm(v)
        if s and s not in out:
            out.append(s)
    return out[:limit]


def prompt_block(taxonomy: dict) -> str:
    """The part of the enrichment prompt that asks for the profile."""
    kinds = [k["kind"] for k in taxonomy.get("kinds", [])][:80]
    groups = taxonomy.get("groups", [])[:30]
    return f"""
Also return "profile": what this product IS, for search. Fields:
  "kind": narrow English name of what it is, singular, lowercase, WITHOUT brand, size or flavour
          ("rice", "green tea", "toilet cleaner", "soft drink", "t-shirt", "phone cover").
  "kind_bn": the kind in Bengali script. "kind_banglish": the kind in romanized Bangla as people type it.
  "parent_kind": one level up ("grain", "tea", "cleaner", "drink", "clothing"), or the kind itself.
  "group": the big family a customer would ask for ("food", "drinks", "cleaning", "personal care",
           "clothing", "electronics"...), lowercase English.
  "brand": the brand if the name or data shows one, else null. Never invent a brand.
  "food_state": one of {list(FOOD_STATES)} — "ready_to_eat" only if it is eaten as it is (bread, chips,
           biscuits, jam, nuggets after heating count as needs_cooking), "ingredient" for raw cooking items
           (rice, flour, oil, spices, sugar), "drink" for anything drunk (tea leaves, coffee, juice, milk),
           "not_food" for everything else.
  "meals": the meals it is usually eaten at, any of {list(MEALS)} — empty unless it is food or drink.
  "uses": 1-6 short English phrases of what it is used for ("toilet", "floor", "dishes", "cooking").
  "search_terms": 8-20 short words or phrases a customer may type for it, mixing English, Bengali
           script and Banglish, including common misspellings. No sentences.
Reuse the shop's existing spelling when this product is the same kind or group:
  existing kinds: {json.dumps(kinds, ensure_ascii=False)}
  existing groups: {json.dumps(groups, ensure_ascii=False)}
"""


def clean(raw) -> dict:
    """Validate the AI's profile. Raises ProfileError when it is unusable."""
    if not isinstance(raw, dict):
        raise ProfileError("The enrichment answer has no product profile.")
    kind = _norm(raw.get("kind"))
    if not kind:
        raise ProfileError("The enrichment answer has no product kind.")
    food_state = _norm(raw.get("food_state")).replace(" ", "_")
    if food_state not in FOOD_STATES:
        food_state = "not_food"
    meals = [m for m in _list(raw.get("meals"), 4) if m in MEALS]
    if food_state == "not_food":
        meals = []
    brand = str(raw.get("brand") or "").strip() or None
    return {
        "kind": kind,
        "kind_bn": str(raw.get("kind_bn") or "").strip(),
        "kind_banglish": _norm(raw.get("kind_banglish")),
        "parent_kind": _norm(raw.get("parent_kind")) or kind,
        "group": _norm(raw.get("group")) or "other",
        "brand": brand,
        "food_state": food_state,
        "meals": meals,
        "uses": _list(raw.get("uses"), 6),
        "search_terms": _list(raw.get("search_terms"), MAX_TERMS),
    }


def kind_terms(profile: dict) -> list[str]:
    """The words that name the product's kind, in every language (also used as product_type_synonyms)."""
    terms = [profile.get("kind"), profile.get("kind_bn"), profile.get("kind_banglish"), profile.get("parent_kind")]
    return [t for t in dict.fromkeys(_norm(t) for t in terms) if t]


def search_texts(name: str, category: str | None, description: str | None, options: str, profile: dict,
                 extra_terms: list[str] | None = None) -> dict:
    """identity / semantic / full texts for the three vectors, built from the profile.

    identity: the product's name and what it is (no description, no option values such as "Free Size").
    semantic: what it is and what it is for, in three languages (what a customer means).
    full:     everything, for the rare query that only the description answers."""
    brand = profile.get("brand") or ""
    kinds = kind_terms(profile)
    identity = " | ".join(filter(None, [name, " ".join(kinds), brand, category or ""]))
    terms = list(dict.fromkeys([*profile.get("search_terms", []), *(extra_terms or [])]))
    semantic = ". ".join(filter(None, [
        f"{profile['kind']} ({profile['parent_kind']}, {profile['group']})",
        " ".join(kinds),
        f"brand {brand}" if brand else "",
        "for " + ", ".join(profile.get("uses") or []) if profile.get("uses") else "",
        "eaten at " + ", ".join(profile.get("meals") or []) if profile.get("meals") else "",
        profile["food_state"].replace("_", " ") if profile["food_state"] != "not_food" else "",
        ", ".join(terms),
    ]))
    full = " ".join(filter(None, [name, category or "", description or "",
                                  f"Options: {options}" if options else "", semantic]))
    return {"identity": identity, "semantic": semantic, "full": full, "type_synonyms": kinds}
