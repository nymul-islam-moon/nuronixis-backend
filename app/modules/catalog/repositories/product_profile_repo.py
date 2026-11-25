"""Queries over the product profile (enriched_metadata->'profile'): the shop's taxonomy and profile filters.

Only products a customer can order (live, not on hold) are read."""
from __future__ import annotations

import uuid

from sqlalchemy import func, or_, text as sql_text
from sqlalchemy.orm import Session

from app import models
from app.modules.catalog.repositories.product_repo import sellable_filter

P = models.Product
_PROFILE = P.enriched_metadata["profile"]


def _field(name: str):
    return func.lower(_PROFILE[name].astext)


def taxonomy_rows(db: Session, page_id: uuid.UUID) -> list[tuple]:
    """(kind, parent_kind, group, brand, food_state, number of products, kind in Bengali, in Banglish) for the Page's catalog.
    A product with several variants counts once."""
    product = func.coalesce(P.group_key, P.base_name, P.product_name)
    rows = (db.query(_PROFILE, product)
            .filter(P.page_id == page_id, *sellable_filter(), _PROFILE["kind"].astext.isnot(None))
            .all())
    counts: dict[tuple, set] = {}
    bengali: dict[tuple, str] = {}
    banglish: dict[tuple, str] = {}
    for profile, key in rows:
        profile = profile or {}
        low = lambda f, p=profile: (str(p.get(f) or "").strip().lower() or None)      # noqa: E731
        k = (low("kind"), low("parent_kind"), low("group"), profile.get("brand") or None, low("food_state"))
        counts.setdefault(k, set()).add(key)
        bengali[k] = bengali.get(k) or profile.get("kind_bn") or None
        banglish[k] = banglish.get(k) or profile.get("kind_banglish") or None
    return [(*k, len(keys), bengali.get(k), banglish.get(k)) for k, keys in counts.items()]


def products_by_profile(db: Session, page_id: uuid.UUID, *, kinds: list[str] | None = None,
                        groups: list[str] | None = None, food_states: list[str] | None = None,
                        meals: list[str] | None = None, brand: str | None = None,
                        max_price: float | None = None, min_price: float | None = None) -> list[models.Product]:
    """Sellable products whose profile matches every filter given (kinds match the kind or the parent kind)."""
    q = db.query(P).filter(P.page_id == page_id, *sellable_filter(), _PROFILE["kind"].astext.isnot(None))
    if kinds:
        low = [k.lower() for k in kinds]
        q = q.filter(or_(_field("kind").in_(low), _field("parent_kind").in_(low)))
    if groups:
        q = q.filter(_field("group").in_([g.lower() for g in groups]))
    if food_states:
        q = q.filter(_field("food_state").in_(food_states))
    if meals:
        q = q.filter(or_(*[_PROFILE["meals"].contains([m]) for m in meals]))
    if brand:
        q = q.filter(func.lower(_PROFILE["brand"].astext) == brand.lower())
    price = func.coalesce(P.discount_price, P.price)
    if max_price is not None:
        q = q.filter(price <= max_price)
    if min_price is not None:
        q = q.filter(price >= min_price)
    return q.all()


def similarity(db: Session, ids: list, query_vector: list[float]) -> dict[str, float]:
    """{product id: closeness to the query (0..1)} over the name and meaning vectors."""
    if not ids or not query_vector:
        return {}
    literal = "[" + ",".join(f"{x:.7f}" for x in query_vector) + "]"
    rows = db.execute(sql_text(f"""
        SELECT id,
               0.5 * COALESCE(1 - (vec_identity <=> '{literal}'::vector), 0)
             + 0.5 * COALESCE(1 - (vec_semantic <=> '{literal}'::vector), 0) AS score
        FROM products WHERE id = ANY(CAST(:ids AS uuid[]))
    """), {"ids": [str(i) for i in ids]}).all()
    return {str(r[0]): float(r[1] or 0) for r in rows}
