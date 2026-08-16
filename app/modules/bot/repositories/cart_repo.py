"""Repository for Cart / CartItem access used by the bot module.

Includes:
  - Cleanup helpers (count_expired / delete_expired) used by the bot scheduler.
  - Per-customer cart lookup + line-item reads used by messenger.py's
    order_intent / cart_modify / checkout_intent flows.
"""
from __future__ import annotations

import uuid
from datetime import timedelta
from typing import List, Optional

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app import models


def get_by_profile_id(db: Session, profile_id: uuid.UUID) -> Optional[models.Cart]:
    """Return the (single) Cart row for a customer profile, or None."""
    return (
        db.query(models.Cart)
        .filter(models.Cart.customer_profile_id == profile_id)
        .first()
    )


def list_items(db: Session, cart_id: uuid.UUID) -> List[models.CartItem]:
    """Return every CartItem belonging to the given cart."""
    return (
        db.query(models.CartItem)
        .filter(models.CartItem.cart_id == cart_id)
        .all()
    )


def count_expired(db: Session, older_than_hours: int) -> int:
    cutoff = func.now() - timedelta(hours=older_than_hours)
    return (
        db.query(func.count(models.Cart.id))
        .filter(models.Cart.last_item_added_at < cutoff)
        .scalar()
        or 0
    )


def delete_expired(db: Session, older_than_hours: int) -> None:
    """Hard-delete carts and their line items older than `older_than_hours`.

    Uses raw SQL to avoid ORM state issues with mixed bulk/ORM deletes."""
    interval_expr = f"INTERVAL '{int(older_than_hours)} hours'"
    db.execute(text(f"""
        DELETE FROM cart_items
        WHERE cart_id IN (
            SELECT id FROM carts
            WHERE last_item_added_at < NOW() - {interval_expr}
        )
    """))
    db.execute(text(f"""
        DELETE FROM carts
        WHERE last_item_added_at < NOW() - {interval_expr}
    """))
    db.commit()
