"""Repository for /page/* endpoints.

Consolidates every raw SQLAlchemy query previously scattered across
app/routers/page.py so the router can stay thin — one repo method per
distinct DB access pattern, one commit boundary per orchestration step.

Everything here is page-scoped: no leaks between two pages that happen to
share a merchant customer.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app import models
from app.core.list_query import ListParams, paginate, search, sorted_by


# ─── Orders (S8.C6 — self-describing, no CustomerProfile join) ─────────────

def list_groups_for_page(
    db: Session, page_id: uuid.UUID, section_status: Optional[str] = None,
) -> list[models.OrderGroup]:
    """List OrderGroups for the page, optionally filtered to groups that
    contain at least one section in the given status. Groups are ordered
    newest-first. Callers should read `.sections` for the underlying rows.
    """
    q = db.query(models.OrderGroup).filter(models.OrderGroup.page_id == page_id)
    if section_status:
        q = q.join(models.Order, models.Order.group_id == models.OrderGroup.id).filter(
            models.Order.status == section_status
        ).distinct()
    return q.order_by(models.OrderGroup.created_at.desc()).all()


ORDER_SORTS = {"created_at": models.OrderGroup.created_at, "total_price": models.OrderGroup.total_price}


def list_groups_page(db: Session, page_id: uuid.UUID, params: ListParams,
                     section_status: Optional[str] = None):
    """(one page of OrderGroups, total): search order code, customer name, phone, transaction id; optional
    section status; sort created_at (default, newest first) or total_price. Read `.sections` for the rows."""
    q = db.query(models.OrderGroup).filter(models.OrderGroup.page_id == page_id)
    if section_status and section_status != "all":
        q = q.filter(models.OrderGroup.id.in_(
            select(models.Order.group_id).where(models.Order.status == section_status)))
    q = search(q, params.q, models.OrderGroup.order_code, models.OrderGroup.customer_name,
               models.OrderGroup.customer_phone, models.OrderGroup.transaction_id)
    q = sorted_by(q, params, ORDER_SORTS, default="created_at", tiebreak=models.OrderGroup.id)
    return paginate(q, params)


def group_counts_by_status(db: Session, page_id: uuid.UUID) -> dict:
    """{status: number of OrderGroups with a section in it, "all": all groups} for the page's tabs."""
    rows = (db.query(models.Order.status, func.count(func.distinct(models.Order.group_id)))
            .join(models.OrderGroup, models.OrderGroup.id == models.Order.group_id)
            .filter(models.OrderGroup.page_id == page_id)
            .group_by(models.Order.status).all())
    counts = {str(getattr(st, "value", st)): n for st, n in rows}
    counts["all"] = (db.query(func.count(models.OrderGroup.id))
                     .filter(models.OrderGroup.page_id == page_id).scalar() or 0)
    return counts


def find_owned_group(
    db: Session, group_id: uuid.UUID, page_id: uuid.UUID,
) -> Optional[models.OrderGroup]:
    return (
        db.query(models.OrderGroup)
        .filter(models.OrderGroup.id == group_id, models.OrderGroup.page_id == page_id)
        .first()
    )


def get_business_profile(db: Session, page_id: uuid.UUID) -> Optional[models.BusinessProfile]:
    return (
        db.query(models.BusinessProfile)
        .filter(models.BusinessProfile.page_id == page_id)
        .first()
    )


def lock_product_for_update(db: Session, product_id: uuid.UUID) -> Optional[models.Product]:
    """SELECT ... FOR UPDATE — used inside a transaction where the caller
    is about to decrement stock. Fails if the row is already row-locked."""
    return (
        db.query(models.Product)
        .filter(models.Product.id == product_id)
        .with_for_update()
        .first()
    )


def find_session(
    db: Session, psid: str, page_id: uuid.UUID,
) -> Optional[models.ConversationSession]:
    return (
        db.query(models.ConversationSession)
        .filter(
            models.ConversationSession.psid == psid,
            models.ConversationSession.page_id == page_id,
        )
        .first()
    )


# ─── Products (page-scoped) ─────────────────────────────────────────────────

def list_products_for_page(
    db: Session, page_id: uuid.UUID, offset: int = 0, limit: int = 50,
) -> list[models.Product]:
    return (
        db.query(models.Product)
        .filter(models.Product.page_id == page_id)
        .order_by(models.Product.created_at, models.Product.id)
        .offset(offset)
        .limit(limit)
        .all()
    )


PRODUCT_SORTS = {
    "created_at": models.Product.created_at,
    "product_name": models.Product.product_name,
    "price": models.Product.price,
    "stock": models.Product.stock,
}


def list_products_page(db: Session, page_id: uuid.UUID, params):
    """One page of a Page's product rows (oldest first unless sorted), searchable by name and category."""
    from app.core.list_query import paginate, search, sorted_by  # noqa: PLC0415
    q = db.query(models.Product).filter(models.Product.page_id == page_id)
    q = search(q, params.q, models.Product.product_name, models.Product.category)
    q = sorted_by(q, params, PRODUCT_SORTS, default="created_at", tiebreak=models.Product.id, default_order="asc")
    return paginate(q, params)


def find_product_for_page(
    db: Session, product_id: uuid.UUID, page_id: uuid.UUID,
) -> Optional[models.Product]:
    return (
        db.query(models.Product)
        .filter(models.Product.id == product_id, models.Product.page_id == page_id)
        .first()
    )


def delete_all_products_for_page(db: Session, page_id: uuid.UUID) -> int:
    return (
        db.query(models.Product)
        .filter(models.Product.page_id == page_id)
        .delete()
    )


def products_summary(db: Session, page_id: uuid.UUID) -> dict:
    """Aggregated catalog overview: totals, stock health, promos,
    per-category counts, last-upload timestamp. Two SQL round-trips."""
    P = models.Product
    scope = db.query(P).filter(P.page_id == page_id)
    from sqlalchemy import Text, cast  # noqa: PLC0415
    product = func.coalesce(P.group_key, cast(P.id, Text))     # a product with its variants counts once

    row = (
        scope.with_entities(
            func.count(func.distinct(product)).label("total_products"),
            func.count(P.id).label("total_variants"),
            func.count(func.distinct(P.category)).label("total_categories"),
            func.sum(case((P.stock > 0, 1), else_=0)).label("in_stock_count"),
            func.sum(case((P.stock == 0, 1), else_=0)).label("out_of_stock_count"),
            func.sum(case((P.sale_status == "hold", 1), else_=0)).label("on_hold_count"),
            func.sum(
                case(
                    (
                        (P.discount_price.isnot(None)) & (P.discount_price < P.price),
                        1,
                    ),
                    else_=0,
                )
            ).label("on_discount_count"),
            func.max(P.created_at).label("last_upload_at"),
        )
        .one()
    )

    cat_rows = (
        scope.with_entities(P.category, func.count(func.distinct(product)))
        .group_by(P.category)
        .order_by(func.count(func.distinct(product)).desc())
        .all()
    )

    return {
        "total_products": int(row.total_products or 0),
        "total_variants": int(row.total_variants or 0),     # stock / hold / discount counts below are per variant
        "total_categories": int(row.total_categories or 0),
        "in_stock_count": int(row.in_stock_count or 0),
        "out_of_stock_count": int(row.out_of_stock_count or 0),
        "on_hold_count": int(row.on_hold_count or 0),
        "on_discount_count": int(row.on_discount_count or 0),
        "last_upload_at": row.last_upload_at,
        "categories": [{"name": name, "count": int(cnt)} for name, cnt in cat_rows],
    }


def update_price_stock_optimistic(
    db: Session,
    *,
    product_id: uuid.UUID,
    current_version: int,
    new_price,
    new_discount_price,
    new_stock: int,
    new_post_link: str,
) -> int:
    """Optimistic-locking update of the safe-to-edit product fields (price,
    discount_price, stock, post_link). None of these feed the embedding or
    LLM enrichment pipeline, so vectors stay valid without re-enrichment.
    Returns rows_updated (0 on concurrent modification, 1 on success).
    Caller commits."""
    return (
        db.query(models.Product)
        .filter(
            models.Product.id == product_id,
            models.Product.version == current_version,
        )
        .update(
            {
                models.Product.price: new_price,
                models.Product.discount_price: new_discount_price,
                models.Product.stock: new_stock,
                models.Product.post_link: new_post_link,
                models.Product.version: current_version + 1,
                models.Product.updated_at: datetime.utcnow(),
            }
        )
    )


def get_product_by_id(db: Session, product_id: uuid.UUID) -> Optional[models.Product]:
    return db.query(models.Product).filter(models.Product.id == product_id).first()


# ─── Auth ───────────────────────────────────────────────────────────────────

def get_page_by_username(db: Session, page_username: str) -> Optional[models.Page]:
    return (
        db.query(models.Page)
        .filter(models.Page.page_username == page_username)
        .first()
    )
