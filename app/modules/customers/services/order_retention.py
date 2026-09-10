"""Order-retention sweep.

Hard-deletes old orders per admin-configured windows. Every timer derives from
existing timestamps (`created_at`, `reviewed_at`, `cancelled_at`) plus config
read from GlobalConfig / PageAccount on every pass, so an admin edit takes
effect on the next nightly run for every page.

Rules (all values in days; buffer = order_retention_buffer_days from config):

    Confirmed  → delete when now > reviewed_at + delivery_days + buffer
    Pending    → delete when now > created_at  + pending_review_days + delivery_days + buffer
    Cancelled  → delete when now > cancelled_at + cancelled_retention_days
    Rejected   → delete when now > reviewed_at  + cancelled_retention_days

`delivery_days` is per-page: `PageAccount.retention_delivery_days` when set,
otherwise `GlobalConfig.default_retention_delivery_days`. Owners cannot touch
this — future paid tiers unlock higher per-page values.

Preorder line rows go with their parent order via the ON DELETE CASCADE we
added on `order_items.order_id`. There is no preorder-safe exclusion — a
preorder order that hits its confirmed timer is deleted with everything else.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app import models
from app.constants import OrderStatus
from app.core import global_config


BUCKETS = ("pending", "confirmed", "cancelled", "rejected")


def _load_config(db: Session) -> dict:
    return {
        "default_delivery_days": global_config.default_retention_delivery_days(db),
        "pending_review_days":   global_config.order_pending_review_days(db),
        "buffer_days":           global_config.order_retention_buffer_days(db),
        "cancelled_days":        global_config.order_cancelled_retention_days(db),
    }


def _page_delivery_days_map(db: Session, cfg_default: int) -> dict:
    """Return {page_id: delivery_days} for every page with a stored override
    plus a `None`-keyed fallback that maps to the global default. Callers
    look up per-order page_id here to compute its personal timer."""
    rows = (
        db.query(models.PageAccount.page_id, models.PageAccount.retention_delivery_days)
        .filter(models.PageAccount.retention_delivery_days.isnot(None))
        .all()
    )
    m = {pid: int(v) for pid, v in rows}
    m[None] = int(cfg_default)
    return m


def _match_confirmed(order, now, page_days, cfg) -> bool:
    if order.status != OrderStatus.CONFIRMED or order.reviewed_at is None:
        return False
    dd = page_days.get(order.page_id, page_days[None])
    return now > order.reviewed_at + timedelta(days=dd + cfg["buffer_days"])


def _match_pending(order, now, page_days, cfg) -> bool:
    if order.status != OrderStatus.AWAITING_ADMIN_REVIEW or order.created_at is None:
        return False
    dd = page_days.get(order.page_id, page_days[None])
    limit = timedelta(days=cfg["pending_review_days"] + dd + cfg["buffer_days"])
    return now > order.created_at + limit


def _match_cancelled(order, now, cfg) -> bool:
    if order.status != OrderStatus.CANCELLED or order.cancelled_at is None:
        return False
    return now > order.cancelled_at + timedelta(days=cfg["cancelled_days"])


def _match_rejected(order, now, cfg) -> bool:
    if order.status != OrderStatus.REJECTED or order.reviewed_at is None:
        return False
    return now > order.reviewed_at + timedelta(days=cfg["cancelled_days"])


def _select_expired(db: Session):
    """Fetch only orders in an eligible status. Every terminal + pending row
    is small; per-order status check runs in Python because the timer needs a
    per-page delivery-days lookup that varies row by row."""
    now = datetime.utcnow()
    cfg = _load_config(db)
    page_days = _page_delivery_days_map(db, cfg["default_delivery_days"])

    orders = (
        db.query(models.Order)
        .filter(
            models.Order.status.in_([
                OrderStatus.CONFIRMED,
                OrderStatus.AWAITING_ADMIN_REVIEW,
                OrderStatus.CANCELLED,
                OrderStatus.REJECTED,
            ])
        )
        .all()
    )

    counts = {b: [] for b in BUCKETS}
    for o in orders:
        if _match_confirmed(o, now, page_days, cfg):
            counts["confirmed"].append(o)
        elif _match_pending(o, now, page_days, cfg):
            counts["pending"].append(o)
        elif _match_cancelled(o, now, cfg):
            counts["cancelled"].append(o)
        elif _match_rejected(o, now, cfg):
            counts["rejected"].append(o)
    return counts


def preview_expired_orders(db: Session) -> dict:
    """Read-only. Returns {pending: N, confirmed: N, cancelled: N, rejected: N}
    — what the next sweep would delete if it ran right now."""
    buckets = _select_expired(db)
    return {k: len(v) for k, v in buckets.items()}


def sweep_expired_orders(db: Session) -> dict:
    """Nightly. Deletes every eligible row. OrderItem rows cascade with the
    parent Order via the FK ON DELETE CASCADE. Returns per-bucket counts."""
    buckets = _select_expired(db)
    deleted = {k: 0 for k in BUCKETS}
    for bucket, orders in buckets.items():
        for o in orders:
            db.delete(o)
            deleted[bucket] += 1
    if any(deleted.values()):
        db.commit()
    return deleted
