"""The shop's own taxonomy, read from its products' profiles: which kinds, groups and brands it sells.

It is what the enrichment AI reuses (so products of one kind share one spelling) and what the question AI
chooses from (so "chal", "cleaning products" or "breakfast" map onto this shop's real kinds). Cached with the
Page's search cache, which every product approval invalidates."""
from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app.modules.catalog.repositories import product_profile_repo
from app.modules.catalog.services.search import search_cache

_CACHE_KEY = "taxonomy:v3"


def build(rows: list[tuple]) -> dict:
    kinds: dict[str, dict] = {}
    groups: dict[str, int] = {}
    brands: dict[str, int] = {}
    for kind, parent, group, brand, food_state, n, *rest in rows:
        if not kind:
            continue
        k = kinds.setdefault(kind, {"kind": kind, "kind_bn": None, "kind_banglish": None, "parent_kind": parent or kind,
                                    "group": group or "other", "food_state": food_state or "not_food", "products": 0})
        k["products"] += int(n or 0)
        k["kind_bn"] = k["kind_bn"] or (rest[0] if rest else None)
        k["kind_banglish"] = k["kind_banglish"] or (rest[1] if len(rest) > 1 else None)
        if group:
            groups[group] = groups.get(group, 0) + int(n or 0)
        if brand:
            brands[brand] = brands.get(brand, 0) + int(n or 0)
    ordered = sorted(kinds.values(), key=lambda k: (-k["products"], k["kind"]))
    return {
        "kinds": ordered,
        "groups": [g for g, _ in sorted(groups.items(), key=lambda kv: -kv[1])],
        "brands": [b for b, _ in sorted(brands.items(), key=lambda kv: -kv[1])],
        "products": sum(k["products"] for k in ordered),
    }


def taxonomy(db: Session, page_id: uuid.UUID) -> dict:
    """{"kinds": [{kind, kind_bn, kind_banglish, parent_kind, group, food_state, products}], "groups": [...], "brands": [...]}."""
    cached = None
    try:
        cached = search_cache.get(str(page_id), _CACHE_KEY)
    except Exception:  # noqa: BLE001 — cache is best-effort
        cached = None
    if cached is not None:
        return cached
    result = build(product_profile_repo.taxonomy_rows(db, page_id))
    try:
        search_cache.set(str(page_id), _CACHE_KEY, result)
    except Exception:  # noqa: BLE001
        pass
    return result


def kind_names(db: Session, page_id: uuid.UUID, n: int = 10) -> list[str]:
    """The shop's main kinds of product, most products first, in Bengali when the AI gave one."""
    return [k.get("kind_bn") or k["kind"] for k in taxonomy(db, page_id).get("kinds", [])[:n]]
