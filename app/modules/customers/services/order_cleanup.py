"""24h auto-cleanup of orders.

Every OrderGroup carries a `cleanup_at` timestamp set at creation to
`now() + 24h`. The hourly sweep deletes any group past that time;
sections + order_items cascade via FK, and customer_checkout_info.order_id
auto-nulls via FK ON DELETE SET NULL so the customer identity survives.

Owner-initiated deletion (DELETE /orders/{id}) is a separate flow.
"""
from __future__ import annotations

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models


def sweep_cleanup_orders(db: Session) -> dict:
    """Delete every OrderGroup whose cleanup_at has passed. Commits
    before returning."""
    q = db.query(models.OrderGroup).filter(
        models.OrderGroup.cleanup_at.isnot(None),
        models.OrderGroup.cleanup_at <= func.now(),
    )
    count = q.count()
    if count == 0:
        return {"deleted": 0}
    q.delete(synchronize_session=False)
    db.commit()
    return {"deleted": count}
