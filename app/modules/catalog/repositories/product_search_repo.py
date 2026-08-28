"""Repository for the product-search cascade (Layers 1 / 1.5 / 2 / 2.5).

The service (`app.modules.catalog.services.search.cascade`) owns tier
resolution, keyword-hit scoring, and cross-layer escalation. Everything in
this module is pure data access — page/category scoping, price filter, and
per-layer SQLAlchemy queries. Layer 3 (adaptive hybrid multi-vector) lives
in `app.modules.catalog.services.search.adaptive` and has its own data-access
seam via `adaptive_repo`.

All queries are page-scoped — Products belong to a Page (a Facebook shop),
so results never leak across pages.
"""
from __future__ import annotations

import re
from decimal import Decimal

from sqlalchemy import func, or_, text as sa_text

from app import models
from app.modules.catalog.services.search.query_normalizer import normalize_query_variants


def _base_query(db, page_id, category: str | None):
    q = (
        db.query(models.Product)
        .filter(
            models.Product.page_id == page_id,
            models.Product.review_status == "live",
        )
    )
    if category:
        q = q.filter(func.lower(models.Product.category) == category.strip().lower())
    return q


def _apply_price_filter(q, min_price, max_price):
    """Apply min/max price filters using effective price (discount_price when
    set, else price)."""
    if min_price is None and max_price is None:
        return q
    effective = func.coalesce(models.Product.discount_price, models.Product.price)
    if min_price is not None:
        q = q.filter(effective >= Decimal(str(min_price)))
    if max_price is not None:
        q = q.filter(effective <= Decimal(str(max_price)))
    return q


def find_by_type_synonyms(
    db,
    page_id,
    query_terms: list[str],
    category: str | None,
    min_price,
    max_price,
    limit: int,
) -> list[models.Product]:
    """Layer 0: GIN array-overlap (&&) on product_type_synonyms.

    Returns products whose type synonym list overlaps the query terms — i.e.,
    at least one term the customer used is an exact match for a stored synonym.
    Runs in < 5ms via the idx_products_type_synonyms_gin index.

    Falls back gracefully when the column is NULL (products enriched before
    this feature was deployed return empty, so the cascade continues)."""
    if not query_terms:
        return []
    return (
        _apply_price_filter(_base_query(db, page_id, category), min_price, max_price)
        .filter(models.Product.product_type_synonyms.overlap(query_terms))
        .limit(limit)
        .all()
    )


def find_exact(
    db,
    page_id,
    normalized: str,
    category: str | None,
    min_price,
    max_price,
    limit: int,
) -> list[models.Product]:
    """Layer 1: case-insensitive product_name equality with cross-script fallback.

    A2 — Products upload in English only, but customers may type the name in
    Bangla script or Banglish. Enrichment stores those forms in
    `enriched_metadata->>'name_bn'` and `->>'name_banglish'`; Layer 1 checks
    all three so a Bangla-script query for "আরং মিল্ক" resolves without falling
    all the way to Layer 3.

    Rows enriched before this feature simply have NULL JSONB keys and the
    English-name equality still fires."""
    variants = normalize_query_variants(normalized)

    # `func.lower` of a JSONB path expression is awkward in SQLAlchemy —
    # emit the paths as text expressions instead.
    name_bn_lower = sa_text("LOWER(enriched_metadata->>'name_bn')")
    name_banglish_lower = sa_text("LOWER(enriched_metadata->>'name_banglish')")

    conditions = [
        func.lower(models.Product.product_name) == variants.en_form,
        name_banglish_lower == variants.en_form,
    ]
    if variants.bn_form:
        conditions.append(name_bn_lower == variants.bn_form.lower())

    return (
        _apply_price_filter(_base_query(db, page_id, category), min_price, max_price)
        .filter(or_(*conditions))
        .limit(limit)
        .all()
    )


def find_keyword_contains(
    db,
    page_id,
    query_words: list[str],
    category: str | None,
    min_price,
    max_price,
    limit: int,
) -> list[models.Product]:
    """Layer 1.5: ILIKE match on product_name + category + semantic_text + name_bn + bangla_search_terms.

    Over-fetches (limit * 3) so the service can rerank by keyword-hit ratio."""
    if not query_words:
        return []

    keyword_filters = []
    for idx, word in enumerate(query_words):
        # Word-boundary regex on name/category — prevents "honey" matching "honeybush".
        # \m / \M are POSIX word-boundary anchors supported by PostgreSQL.
        pattern = rf'\m{re.escape(word)}\M'
        keyword_filters.append(models.Product.product_name.op('~*')(pattern))
        keyword_filters.append(models.Product.category.op('~*')(pattern))
        # Substring is fine for prose/JSONB fields where adjacency is expected.
        keyword_filters.append(func.lower(models.Product.semantic_text).contains(word))
        # Gap 5 — Bangla script queries match enriched_metadata name fields.
        # JSONB text operators don't support word-boundary regex; substring is
        # safe for Bangla because word boundaries differ from Latin script.
        keyword_filters.append(
            sa_text(f"LOWER(enriched_metadata->>'name_bn') LIKE :bn{idx}").bindparams(**{f"bn{idx}": f"%{word}%"})
        )
        keyword_filters.append(
            sa_text(f"LOWER(enriched_metadata->>'bangla_search_terms') LIKE :bst{idx}").bindparams(**{f"bst{idx}": f"%{word}%"})
        )

    q = _apply_price_filter(
        _base_query(db, page_id, category).filter(or_(*keyword_filters)),
        min_price,
        max_price,
    )
    return q.limit(limit * 3).all()


# C2 — relaxed threshold for the backfill pass. Chosen so genuine near-matches
# (typos, missing spaces) still surface while cross-category noise stays out.
_FUZZY_BACKFILL_THRESHOLD = 0.20


def _run_fuzzy_pass(
    db, page_id, normalized, category, min_price, max_price, threshold, limit,
) -> list[tuple[models.Product, float]]:
    similarity = func.similarity(models.Product.product_name, normalized)
    return (
        _apply_price_filter(_base_query(db, page_id, category), min_price, max_price)
        .with_entities(models.Product, similarity.label("sim"))
        .filter(similarity > threshold)
        .order_by(similarity.desc())
        .limit(limit)
        .all()
    )


def find_fuzzy(
    db,
    page_id,
    normalized: str,
    category: str | None,
    min_price,
    max_price,
    threshold: float,
    limit: int,
) -> list[tuple[models.Product, float]]:
    """Layer 2: pg_trgm similarity on product_name — returns (product, sim) pairs
    ordered by similarity desc.

    C2 — when SEARCH_FUZZY_BACKFILL_ENABLED and the strict pass returns fewer
    than 2 rows, run a second relaxed pass at a lower threshold to surface
    near-matches. Backfill hits keep the same shape and are appended after
    strict ones so cascade tier logic stays untouched."""
    # Lazy import — settings is imported here (not at module top) to keep this
    # module cheap to import from workers that don't need config.
    from app.core.settings import settings

    strict = _run_fuzzy_pass(
        db, page_id, normalized, category, min_price, max_price, threshold, limit,
    )
    if not settings.SEARCH_FUZZY_BACKFILL_ENABLED or len(strict) >= 2:
        return strict

    already = {row[0].id for row in strict}
    relaxed = _run_fuzzy_pass(
        db, page_id, normalized, category, min_price, max_price,
        _FUZZY_BACKFILL_THRESHOLD, limit,
    )
    merged = list(strict)
    for product, sim in relaxed:
        if product.id in already:
            continue
        merged.append((product, sim))
        if len(merged) >= limit:
            break
    return merged


def find_fulltext(
    db,
    page_id,
    normalized: str,
    category: str | None,
    min_price,
    max_price,
    limit: int,
) -> list[models.Product]:
    """Layer 2.5: Postgres full-text search on semantic_text.

    Raises whatever the DB raises — the service catches and rolls back."""
    q = _apply_price_filter(_base_query(db, page_id, category), min_price, max_price)
    tsvector = func.to_tsvector("simple", models.Product.semantic_text)
    tsquery = func.plainto_tsquery("simple", normalized)
    return q.filter(tsvector.op("@@")(tsquery)).limit(limit).all()
