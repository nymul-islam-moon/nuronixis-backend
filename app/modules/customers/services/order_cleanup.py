"""24h auto-cleanup of orders.

Behavior:
  - When an Order row is created via order-form submission, a matching row
    is written to `cleanup_orders` with `clean_up_time = now() + 24h`.
  - `sweep_cleanup_orders` deletes every Order whose `clean_up_time` has
    passed. OrderItem + cleanup_orders rows cascade via FK ON DELETE CASCADE.
  - CustomerCheckoutInfo is NOT touched — the saved-address memory is the
    permanent counterpart of the ephemeral Order rows.

Page owners must confirm/reject orders within the 24h window; otherwise
the row is dropped. The customer's Messenger conversation is unaffected.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app import models


CLEANUP_WINDOW = timedelta(hours=24)


def schedule_for(db: Session, order: models.Order) -> models.CleanupOrder:
    """Insert a cleanup row for `order`. Idempotent — noop if one already
    exists. Caller owns transaction scope (piggybacks the order-create
    commit)."""
    existing = db.query(models.CleanupOrder).filter(
        models.CleanupOrder.order_id == order.id,
    ).first()
    if existing is not None:
        return existing
    row = models.CleanupOrder(
        order_id=order.id,
        clean_up_time=datetime.utcnow() + CLEANUP_WINDOW,
    )
    db.add(row)
    return row


def sweep_cleanup_orders(db: Session) -> dict:
    """Delete every Order whose cleanup_orders.clean_up_time is in the past.
    Returns a summary dict with the count deleted. Commits before returning.
    """
    now = datetime.utcnow()
    due = db.query(models.CleanupOrder).filter(
        models.CleanupOrder.clean_up_time <= now,
    ).all()
    order_ids = [row.order_id for row in due]
    if not order_ids:
        return {"deleted": 0}
    db.query(models.Order).filter(
        models.Order.id.in_(order_ids),
    ).delete(synchronize_session=False)
    db.commit()
    return {"deleted": len(order_ids)}
