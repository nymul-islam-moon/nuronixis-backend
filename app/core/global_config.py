"""GlobalConfig read helpers.

Thin wrappers over models.GlobalConfig for keys used across the subscription
lifecycle (grace window + Bangla templates seeded from
backend/config/subscription_packages.json).

Writes go through the admin CRUD; this module is read-only.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.modules.billing.repositories import global_config_repo

DEFAULT_GRACE_PERIOD_DAYS = 15
DEFAULT_HALT_MESSAGE_BANGLA = "সেবার মেয়াদ শেষ — রিচার্জ করুন"
DEFAULT_GRACE_MESSAGE_TEMPLATE_BANGLA = (
    "সার্ভার শেষ — {days} দিনে সব ডেটা মুছে যাবে। এখনই রিচার্জ করুন।"
)

# Order-retention defaults — read by order_retention.sweep_expired_orders.
# All overridable via GlobalConfig from the admin retention-settings page.
DEFAULT_RETENTION_DELIVERY_DAYS = 8      # per-page delivery-days baseline; PageAccount.retention_delivery_days overrides
DEFAULT_ORDER_PENDING_REVIEW_DAYS = 3    # extra days a pending order may sit unreviewed before it counts as abandoned
DEFAULT_ORDER_RETENTION_BUFFER_DAYS = 7  # safety margin added after delivery/pending window
DEFAULT_ORDER_CANCELLED_RETENTION_DAYS = 3  # cancelled + rejected orders kept this many days


def _get(db: Session, key: str):
    return global_config_repo.get_value(db, key)


def grace_period_days(db: Session) -> int:
    raw = _get(db, "grace_period_days")
    if raw is None:
        return DEFAULT_GRACE_PERIOD_DAYS
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_GRACE_PERIOD_DAYS


def halt_message_bangla(db: Session) -> str:
    return _get(db, "halt_message_bangla") or DEFAULT_HALT_MESSAGE_BANGLA


def grace_message_bangla(db: Session, days_remaining: int) -> str:
    template = _get(db, "grace_message_bangla_template") or DEFAULT_GRACE_MESSAGE_TEMPLATE_BANGLA
    return template.replace("{days}", str(max(0, days_remaining)))


def _int_or_default(db: Session, key: str, default: int) -> int:
    raw = _get(db, key)
    if raw is None:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def default_retention_delivery_days(db: Session) -> int:
    return _int_or_default(db, "default_retention_delivery_days", DEFAULT_RETENTION_DELIVERY_DAYS)


def order_pending_review_days(db: Session) -> int:
    return _int_or_default(db, "order_pending_review_days", DEFAULT_ORDER_PENDING_REVIEW_DAYS)


def order_retention_buffer_days(db: Session) -> int:
    return _int_or_default(db, "order_retention_buffer_days", DEFAULT_ORDER_RETENTION_BUFFER_DAYS)


def order_cancelled_retention_days(db: Session) -> int:
    return _int_or_default(db, "order_cancelled_retention_days", DEFAULT_ORDER_CANCELLED_RETENTION_DAYS)
