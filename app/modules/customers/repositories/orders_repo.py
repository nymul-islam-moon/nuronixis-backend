"""Repository layer for orders/checkout service — raw SQL only, no commits."""
import uuid
from typing import Iterable, List, Optional
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models


def list_cart_items(db: Session, cart_id: uuid.UUID) -> List[models.CartItem]:
    """Return every CartItem belonging to the given cart."""
    return (
        db.query(models.CartItem)
        .filter(models.CartItem.cart_id == cart_id)
        .all()
    )


def similarity_score(db: Session, product_name: str, normalized: str) -> Optional[float]:
    """pg_trgm similarity score between two strings, evaluated in the DB."""
    return db.query(func.similarity(product_name, normalized)).scalar()


def get_active_draft_order(
    db: Session, profile_id: uuid.UUID
) -> Optional[models.Order]:
    """Return the most recent 'draft' Order for a CustomerProfile, or None.

    There should normally be at most one draft at a time — sorting by
    created_at desc is defensive against retry cases where two drafts co-exist.
    """
    return (
        db.query(models.Order)
        .filter(
            models.Order.customer_profile_id == profile_id,
            models.Order.status == "draft",
        )
        .order_by(models.Order.created_at.desc())
        .first()
    )


def get_order_by_status(
    db: Session, profile_id: uuid.UUID, statuses: Iterable[str]
) -> Optional[models.Order]:
    """Return the first Order matching any of the given statuses for a
    customer profile, or None. Used by checkout_intent to detect an already-
    in-flight order (draft or pending) before starting a new one."""
    return (
        db.query(models.Order)
        .filter(
            models.Order.customer_profile_id == profile_id,
            models.Order.status.in_(list(statuses)),
        )
        .first()
    )
