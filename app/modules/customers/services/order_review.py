"""S8.M11 / S8.M12 — admin order-review service.

Pass-through helpers so the admin router (modules/admin) never imports
customer repositories directly (module-boundary rule 2).
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from app import models
from app.modules.customers.repositories import orders_repo


def list_awaiting_review(
    db: Session, page_id: Optional[uuid.UUID] = None,
    offset: int = 0, limit: int = 50,
) -> dict:
    rows, total = orders_repo.list_awaiting_review(db, page_id, offset, limit)
    return {"items": rows, "total": total, "offset": offset, "limit": limit}


def get_order(db: Session, order_id: uuid.UUID) -> Optional[models.Order]:
    return orders_repo.get_order_by_id(db, order_id)


def approve(db: Session, order_id: uuid.UUID, admin_id: uuid.UUID) -> models.Order:
    order = orders_repo.get_order_by_id(db, order_id)
    if order is None or order.status != "awaiting_admin_review":
        return None
    order.status = "confirmed"
    order.reviewed_by_admin_id = admin_id
    order.reviewed_at = datetime.utcnow()
    db.commit()
    db.refresh(order)
    return order


def reject(db: Session, order_id: uuid.UUID, admin_id: uuid.UUID, note: str) -> models.Order:
    order = orders_repo.get_order_by_id(db, order_id)
    if order is None or order.status != "awaiting_admin_review":
        return None
    order.status = "rejected"
    order.admin_note = note
    order.reviewed_by_admin_id = admin_id
    order.reviewed_at = datetime.utcnow()
    db.commit()
    db.refresh(order)
    return order
