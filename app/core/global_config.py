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


