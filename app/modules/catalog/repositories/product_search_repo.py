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
from difflib import SequenceMatcher

from sqlalchemy import func, or_, text as sa_text

from app import models
from app.constants import ReviewStatus, SaleStatus
from app.modules.catalog.services.search.query_normalizer import normalize_query_variants


def _base_query(db, page_id, category: str | None):
    q = (
        db.query(models.Product)
        .filter(
            models.Product.page_id == page_id,
            models.Product.review_status == ReviewStatus.LIVE,
            # Held products stay in the catalog but are never offered.
            models.Product.sale_status == SaleStatus.CONTINUE,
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


def find_by_attributes(
    db,
    page_id,
    attributes: dict,
    category: str | None,
    min_price,
    max_price,
    limit: int,
    vertical_hint: str | None = None,
) -> list[models.Product]:
    """Phase 4 — schema-driven attribute filter layer.

    Iterates the caller's `attributes` dict; for each key, looks up the schema
    definition (from attribute_schemas.SchemaRegistry) to pick the SQL operator
    (?| for array_any, ?& for array_all, ->>= for exact, integer range for
    range_int, ->> 'true'/'false' for bool). Works for ANY vertical the
    analyzer produced — grocery, electronics, medicine, clothing, etc.

    Range attributes expose two request keys: `<attr>_min` and `<attr>_max`
    (e.g. spice_level_min / spice_level_max). Both, either, or neither may be
    set.

    When `vertical_hint` is supplied, results are soft-boosted so same-vertical
    products sort first without hard-excluding cross-vertical matches. When
    None, no vertical filtering — every product on the page competes equally.

    Returns [] when the request has no schema-known attribute keys."""
    from app.modules.catalog.services.attribute_schemas import schemas as _schemas

    # Resolve which schema to consult per key. When vertical_hint is set, only
    # that vertical's schema is consulted (deterministic). Without a hint, walk
    # every known vertical looking for the key — first match wins (analyzer
    # rarely omits vertical_hint, and this is a defensive path).
    def _lookup_spec(key: str) -> dict | None:
        if vertical_hint:
            return _schemas.get(vertical_hint).get(key)
        for v in _schemas.known_verticals():
            spec = _schemas.get(v).get(key)
            if spec:
                return spec
        return None

    # Split range_int compound keys ("spice_level_min", "spice_level_max") into
    # (base_key, side). Non-compound keys pass through unchanged.
    def _split_range_key(key: str) -> tuple[str, str | None]:
        if key.endswith("_min"):
            base = key[:-4]
            spec = _lookup_spec(base)
            if spec and spec.get("type") == "range_int":
                return base, "min"
        if key.endswith("_max"):
            base = key[:-4]
            spec = _lookup_spec(base)
            if spec and spec.get("type") == "range_int":
                return base, "max"
        return key, None

    q = _apply_price_filter(_base_query(db, page_id, category), min_price, max_price)
    applied = 0

    for raw_key, raw_val in (attributes or {}).items():
        if raw_val in (None, "", [], {}):
            continue
        base_key, side = _split_range_key(raw_key)
        spec = _lookup_spec(base_key)
        if not spec:
            continue

        t = spec.get("type")
        path = f"enriched_metadata->'attributes'->'{base_key}'"

        if t == "array_any" and isinstance(raw_val, list):
            q = q.filter(sa_text(f"{path} ?| :v").bindparams(v=list(raw_val)))
            applied += 1
        elif t == "array_all" and isinstance(raw_val, list):
            q = q.filter(sa_text(f"{path} ?& :v").bindparams(v=list(raw_val)))
            applied += 1
        elif t == "exact":
            val = raw_val[0] if isinstance(raw_val, list) and raw_val else raw_val
            q = q.filter(sa_text(
                f"enriched_metadata->'attributes'->>'{base_key}' = :v"
            ).bindparams(v=str(val).lower()))
            applied += 1
        elif t == "range_int":
            try:
                ival = int(raw_val)
            except (TypeError, ValueError):
                continue
            cmp = ">=" if side == "min" else ("<=" if side == "max" else "=")
            q = q.filter(sa_text(
                f"(enriched_metadata->'attributes'->>'{base_key}')::int {cmp} :v"
            ).bindparams(v=ival))
            applied += 1
        elif t == "bool":
            wanted = "true" if bool(raw_val) else "false"
            q = q.filter(sa_text(
                f"enriched_metadata->'attributes'->>'{base_key}' = :v"
            ).bindparams(v=wanted))
            applied += 1

    if applied == 0:
        return []

    # Soft same-vertical boost — ORDER BY (resolved_vertical = hint) DESC so
    # matches inside the hinted vertical sort first, without hard-excluding
    # others. Followed by sold_count DESC as a tiebreaker.
    order_clauses = []
    if vertical_hint:
        order_clauses.append(
            sa_text("CASE WHEN resolved_vertical = :vh THEN 1 ELSE 0 END DESC")
            .bindparams(vh=vertical_hint)
        )
    order_clauses.append(models.Product.sold_count.desc())

    return q.order_by(*order_clauses).limit(limit * 3).all()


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
        # Use word-boundary regex on semantic_text too — plain substring causes
        # false positives (e.g. "banana" matching "jibananashok" in soap text).
        keyword_filters.append(models.Product.semantic_text.op('~*')(pattern))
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


# C2 — relaxed threshold for the backfill pass. Raised from 0.20 to 0.30
# because word_similarity scores higher than full-string similarity, so 0.20
# lets clearly unrelated words (e.g. "computer" → "cooking") slip through.
_FUZZY_BACKFILL_THRESHOLD = 0.30

# Minimum SequenceMatcher character-overlap ratio used by the post-SQL
# sanity filter below. Keeps typos ("sugger"→"sugar" ≈ 0.73) while rejecting
# suffix collisions ("laptop"→"top" ≈ 0.67 but word is too short, filtered by
# the length gate first).
_FUZZY_CHAR_RATIO_MIN = 0.55
# A product-name word must be at least this fraction of the query length to
# be considered a valid typo target. Blocks "laptop" (len 6) from matching
# "top" (len 3) since 3/6 = 0.50 < 0.65.
_FUZZY_WORD_LEN_RATIO = 0.65


def _is_genuine_fuzzy_match(query: str, product_name: str) -> bool:
    """Return True when at least one word in product_name is long enough *and*
    character-similar enough to query to represent a real typo correction.

    Rejects cases like "laptop" → "Detergent - Top Load" where word_similarity
    fires on the "top" suffix of "laptop" — that word is too short (len 3 vs
    query len 6) to be a typo of "laptop"."""
    q = query.lower()
    min_len = max(3, len(q) * _FUZZY_WORD_LEN_RATIO)
    words = re.findall(r'[a-zঀ-৿]+', product_name.lower())
    for word in words:
        if len(word) >= min_len:
            if SequenceMatcher(None, q, word).ratio() >= _FUZZY_CHAR_RATIO_MIN:
                return True
    return False


def _run_fuzzy_pass(
    db, page_id, normalized, category, min_price, max_price, threshold, limit,
) -> list[tuple[models.Product, float]]:
    # word_similarity(query, name) scores the query against the best-matching
    # word inside the product name — "sugger" vs "Sugar - Cane (2kg/L)" scores
    # ~0.6 instead of ~0.15 with full-string similarity, so short typo queries
    # correctly surface all matching products rather than zero.
    similarity = func.word_similarity(normalized, models.Product.product_name)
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
    # Post-SQL sanity filter: drop products where no word in the name is long
    # enough and character-similar enough to be a genuine typo of the query.
    # Catches suffix collisions like "laptop" → "Detergent - Top Load" (the
    # word "top" scores high on trigrams but is too short to be a typo of "laptop").
    strict = [(p, s) for p, s in strict if _is_genuine_fuzzy_match(normalized, p.product_name)]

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
        if not _is_genuine_fuzzy_match(normalized, product.product_name):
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


def catalog_words(db, page_id, words: list[str]) -> set[str]:
    """Those of `words` this Page's catalog uses: inside a live product's name or among its type words.
    The shop's own data decides which words of a message are product words, not a list of filler words."""
    clean = list(dict.fromkeys(w.replace("%", "").replace("_", "") for w in words if len(w) >= 2))[:12]
    if not clean:
        return set()
    P = models.Product
    cols = [func.bool_or(or_(P.product_name.ilike(f"%{w}%"), P.product_type_synonyms.any(w))) for w in clean]
    row = db.query(*cols).filter(P.page_id == page_id, P.review_status == ReviewStatus.LIVE).one()
    return {w for w, used in zip(clean, row) if used}
