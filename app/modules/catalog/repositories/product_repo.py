"""Repository for the Product model.

Products belong to a single Page. Add page-scoped query methods here and
migrate call sites over from ad-hoc db.query() as each site is touched.
"""
from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app import models


def count_for_page(db: Session, page_id: uuid.UUID) -> int:
    return (
        db.query(models.Product)
        .filter(models.Product.page_id == page_id)
        .count()
    )


def count_live_for_page(db: Session, page_id: uuid.UUID) -> int:
    """Products the bot will actually serve — normalization_status = 'ok'."""
    return (
        db.query(models.Product)
        .filter(
            models.Product.page_id == page_id,
            models.Product.normalization_status == "ok",
        )
        .count()
    )


def cost_totals_for_page(db: Session, page_id: uuid.UUID) -> tuple[float, float]:
    """Sum of enrichment cost across every product on this page.
    Returns (usd, bdt) as plain floats — DB stores Decimal but we serialise
    to JSON for the admin UI, and admin UI doesn't care about sub-cent precision."""
    from sqlalchemy import func
    row = (
        db.query(
            func.coalesce(func.sum(models.Product.cost_usd), 0),
            func.coalesce(func.sum(models.Product.cost_bdt), 0),
        )
        .filter(models.Product.page_id == page_id)
        .one()
    )
    return float(row[0] or 0), float(row[1] or 0)


def get_by_id_for_page(db: Session, product_id: uuid.UUID, page_id: uuid.UUID) -> models.Product | None:
    return (
        db.query(models.Product)
        .filter(models.Product.id == product_id, models.Product.page_id == page_id)
        .first()
    )


def get_by_name_for_page(
    db: Session, page_id: uuid.UUID, product_name: str
) -> models.Product | None:
    """S7.M2 — case-insensitive lookup of a live product by name on a page.
    Used by the page-owner upload flow to detect duplicates before
    creating a redundant draft."""
    from sqlalchemy import func
    needle = (product_name or "").strip()
    if not needle:
        return None
    return (
        db.query(models.Product)
        .filter(
            models.Product.page_id == page_id,
            func.lower(models.Product.product_name) == needle.lower(),
        )
        .first()
    )


def find_by_post_link_for_page(
    db: Session, page_id: uuid.UUID, url: str
) -> models.Product | None:
    """Match a customer-supplied URL against stored product post_links on this
    page. Case-insensitive, two-way substring match so a shortened or
    query-string variant still resolves to the same product."""
    from sqlalchemy import func
    needle = (url or "").strip()
    if not needle:
        return None
    lowered = needle.lower()
    exact = (
        db.query(models.Product)
        .filter(
            models.Product.page_id == page_id,
            models.Product.normalization_status == "ok",
            models.Product.post_link.isnot(None),
            func.lower(models.Product.post_link) == lowered,
        )
        .first()
    )
    if exact is not None:
        return exact
    candidates = (
        db.query(models.Product)
        .filter(
            models.Product.page_id == page_id,
            models.Product.normalization_status == "ok",
            models.Product.post_link.isnot(None),
        )
        .all()
    )
    for product in candidates:
        stored = (product.post_link or "").lower()
        if stored and (stored in lowered or lowered in stored):
            return product
    return None


def list_product_names_for_page(db: Session, page_id: uuid.UUID) -> list[str]:
    """Return every product_name already stored for a page — used by the upload
    pipeline to dedup rows before spending any LLM/embedding budget."""
    return [
        pname for (pname,) in
        db.query(models.Product.product_name)
        .filter(models.Product.page_id == page_id)
        .all()
    ]


def list_for_page(
    db: Session,
    page_id: uuid.UUID,
    offset: int = 0,
    limit: int = 20,
    only_ok: bool = False,
) -> list[models.Product]:
    """List products for a page, newest first. If only_ok, filter to
    normalization_status == 'ok' (used by the page-owner view)."""
    q = db.query(models.Product).filter(models.Product.page_id == page_id)
    if only_ok:
        q = q.filter(models.Product.normalization_status == "ok")
    return q.order_by(models.Product.created_at.desc()).offset(offset).limit(limit).all()


def list_all_for_page(db: Session, page_id: uuid.UUID) -> list[models.Product]:
    """Return every product for a page (used by admin cost summary)."""
    return (
        db.query(models.Product)
        .filter(models.Product.page_id == page_id)
        .all()
    )


def list_distinct_categories_for_page(
    db: Session, page_id: uuid.UUID
) -> list[str | None]:
    """Return each distinct category value present on a page's products.
    Used by the bot's category-anchor detection to decide whether to filter."""
    rows = (
        db.query(models.Product.category)
        .filter(models.Product.page_id == page_id)
        .distinct()
        .all()
    )
    return [cat for (cat,) in rows]


def list_by_category_for_page(
    db: Session,
    page_id: uuid.UUID,
    category: str,
    limit: int = 6,
) -> list[models.Product]:
    """Return up to `limit` products in a specific category for a page,
    highest-stock first (ties broken by id). Used by the bot's category
    upsell when the exact-product search misses."""
    return (
        db.query(models.Product)
        .filter(
            models.Product.page_id == page_id,
            models.Product.category == category,
        )
        .order_by(models.Product.stock.desc(), models.Product.id)
        .limit(limit)
        .all()
    )


def get_by_id(db: Session, product_id: uuid.UUID) -> models.Product | None:
    return db.query(models.Product).filter(models.Product.id == product_id).first()


def first_created_at_by_page(db: Session, page_ids: list[uuid.UUID]) -> dict:
    """S3.M6 — returns {page_id: earliest_product_created_at} for the given
    pages. Pages with no products are omitted. One aggregation query."""
    from sqlalchemy import func
    if not page_ids:
        return {}
    rows = (
        db.query(
            models.Product.page_id,
            func.min(models.Product.created_at).label("first_at"),
        )
        .filter(models.Product.page_id.in_(page_ids))
        .group_by(models.Product.page_id)
        .all()
    )
    return {r.page_id: r.first_at for r in rows}


def set_stock(db: Session, product: models.Product, new_stock: int) -> models.Product:
    product.stock = new_stock
    db.commit()
    db.refresh(product)
    return product


def delete_by_id(db: Session, product_id: uuid.UUID) -> str | None:
    """Admin-side bulk-delete: no page-scope required. Returns product_name."""
    product = db.query(models.Product).filter(models.Product.id == product_id).first()
    if not product:
        return None
    name = product.product_name
    upload = (
        db.query(models.ProductUpload)
        .filter(models.ProductUpload.final_product_id == product_id)
        .first()
    )
    if upload:
        db.delete(upload)
    db.delete(product)
    db.commit()
    return name


def delete_with_upload_cleanup(db: Session, product_id: uuid.UUID, page_id: uuid.UUID) -> str | None:
    """Delete a product and its linked ProductUpload record. Returns product_name or None if not found."""
    product = get_by_id_for_page(db, product_id, page_id)
    if not product:
        return None
    name = product.product_name
    # Clean up the linked ProductUpload if one exists
    upload = (
        db.query(models.ProductUpload)
        .filter(models.ProductUpload.final_product_id == product_id)
        .first()
    )
    if upload:
        db.delete(upload)
    db.delete(product)
    db.commit()
    return name
