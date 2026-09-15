"""24h auto-cleanup of orders.

Every Order carries a `cleanup_at` timestamp set at creation to `now() + 24h`.
The hourly sweep deletes any Order past that time; order_items cascade via FK,
and customer_checkout_info.order_id auto-nulls via FK ON DELETE SET NULL so the
customer identity survives.

Owner-initiated deletion (page.py DELETE /orders/{id}) is a separate flow —
it also nukes the linked customer_checkout_info row, which this sweep does
not do.
"""
from __future__ import annotations

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models


def sweep_cleanup_orders(db: Session) -> dict:
    """Delete every Order whose cleanup_at has passed. Commits before
    returning. Returns a summary dict for system_log."""
    q = db.query(models.Order).filter(
        models.Order.cleanup_at.isnot(None),
        models.Order.cleanup_at <= func.now(),
    )
    count = q.count()
    if count == 0:
        return {"deleted": 0}
    q.delete(synchronize_session=False)
    db.commit()
    return {"deleted": count}
