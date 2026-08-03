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

from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app import models


# ─── Orders + owning profile ────────────────────────────────────────────────

def list_orders_for_page(
    db: Session, page_id: uuid.UUID, status: Optional[str] = None,
) -> list[tuple[models.Order, models.CustomerProfile]]:
    q = (
        db.query(models.Order, models.CustomerProfile)
        .join(models.CustomerProfile, models.Order.customer_profile_id == models.CustomerProfile.id)
        .filter(models.CustomerProfile.page_id == page_id)
    )
    if status:
        q = q.filter(models.Order.status == status)
    return q.order_by(models.Order.created_at.desc()).all()


def find_owned_order(
    db: Session, order_id: uuid.UUID, page_id: uuid.UUID,
) -> Optional[tuple[models.Order, models.CustomerProfile]]:
    return (
        db.query(models.Order, models.CustomerProfile)
        .join(models.CustomerProfile, models.Order.customer_profile_id == models.CustomerProfile.id)
        .filter(models.Order.id == order_id, models.CustomerProfile.page_id == page_id)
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


# ─── Customer profiles ──────────────────────────────────────────────────────

def list_profiles_for_page(db: Session, page_id: uuid.UUID) -> list[models.CustomerProfile]:
    return (
        db.query(models.CustomerProfile)
        .filter(models.CustomerProfile.page_id == page_id)
        .order_by(models.CustomerProfile.id)
        .all()
    )


def count_orders_for_profile(db: Session, profile_id: uuid.UUID) -> int:
    return (
        db.query(models.Order)
        .filter(models.Order.customer_profile_id == profile_id)
        .count()
    )


def find_profile_for_page(
    db: Session, profile_id: uuid.UUID, page_id: uuid.UUID,
) -> Optional[models.CustomerProfile]:
    return (
        db.query(models.CustomerProfile)
        .filter(
            models.CustomerProfile.id == profile_id,
            models.CustomerProfile.page_id == page_id,
        )
        .first()
    )


# ─── Cart ───────────────────────────────────────────────────────────────────

def find_cart_for_profile(db: Session, profile_id: uuid.UUID) -> Optional[models.Cart]:
    return (
        db.query(models.Cart)
        .filter(models.Cart.customer_profile_id == profile_id)
        .first()
    )


def list_cart_items(db: Session, cart_id: uuid.UUID) -> list[models.CartItem]:
    return (
        db.query(models.CartItem)
        .filter(models.CartItem.cart_id == cart_id)
        .all()
    )


def delete_cart_items(db: Session, cart_id: uuid.UUID) -> int:
    return (
        db.query(models.CartItem)
        .filter(models.CartItem.cart_id == cart_id)
        .delete()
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

    row = (
        scope.with_entities(
            func.count(P.id).label("total_products"),
            func.count(func.distinct(P.category)).label("total_categories"),
            func.sum(case((P.stock > 0, 1), else_=0)).label("in_stock_count"),
            func.sum(case((P.stock == 0, 1), else_=0)).label("out_of_stock_count"),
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
        scope.with_entities(P.category, func.count(P.id))
        .group_by(P.category)
        .order_by(func.count(P.id).desc())
        .all()
    )

    return {
        "total_products": int(row.total_products or 0),
        "total_categories": int(row.total_categories or 0),
        "in_stock_count": int(row.in_stock_count or 0),
        "out_of_stock_count": int(row.out_of_stock_count or 0),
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
    new_stock: int,
) -> int:
    """Optimistic-locking price/stock update. Returns rows_updated (0 on
    concurrent modification, 1 on success). Caller commits."""
    return (
        db.query(models.Product)
        .filter(
            models.Product.id == product_id,
            models.Product.version == current_version,
        )
        .update(
            {
                models.Product.price: new_price,
                models.Product.stock: new_stock,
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
