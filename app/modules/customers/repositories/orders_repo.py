"""S8.C6 — repository layer for orders. Cart / CartItem helpers removed;
orders now key on (page_id, psid) directly since CustomerProfile is gone."""
from __future__ import annotations

import uuid
from typing import Iterable, Optional
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models


def similarity_score(db: Session, product_name: str, normalized: str) -> Optional[float]:
    """pg_trgm similarity score between two strings, evaluated in the DB."""
    return db.query(func.similarity(product_name, normalized)).scalar()


def get_active_draft_order(
    db: Session, page_id: uuid.UUID, psid: str
) -> Optional[models.Order]:
    """Return the most recent 'draft' Order for a customer, or None."""
    return (
        db.query(models.Order)
        .filter(
            models.Order.page_id == page_id,
            models.Order.psid == psid,
            models.Order.status == "draft",
        )
        .order_by(models.Order.created_at.desc())
        .first()
    )


def get_order_by_status(
    db: Session, page_id: uuid.UUID, psid: str, statuses: Iterable[str]
) -> Optional[models.Order]:
    """First Order for this (page_id, psid) matching any of the given statuses."""
    return (
        db.query(models.Order)
        .filter(
            models.Order.page_id == page_id,
            models.Order.psid == psid,
            models.Order.status.in_(list(statuses)),
        )
        .first()
    )
