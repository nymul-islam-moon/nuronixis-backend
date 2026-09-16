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
    """Delete every OrderGroup whose cleanup_at has passed. Sections
    cascade via FK, order_items cascade behind that, and
    customer_checkout_info.order_id auto-nulls.

    A legacy pass follows for any un-grouped orders (shouldn't happen
    post-backfill, but the guard is cheap)."""
    g_q = db.query(models.OrderGroup).filter(
        models.OrderGroup.cleanup_at.isnot(None),
        models.OrderGroup.cleanup_at <= func.now(),
    )
    g_count = g_q.count()
    if g_count:
        g_q.delete(synchronize_session=False)

    o_q = db.query(models.Order).filter(
        models.Order.group_id.is_(None),
        models.Order.cleanup_at.isnot(None),
        models.Order.cleanup_at <= func.now(),
    )
    o_count = o_q.count()
    if o_count:
        o_q.delete(synchronize_session=False)

    if g_count or o_count:
        db.commit()
    return {"deleted": g_count + o_count, "groups": g_count, "orphan_orders": o_count}
