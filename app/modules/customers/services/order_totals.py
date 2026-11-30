"""Lifetime count of confirmed orders and of the customers they served: per Page and for the whole system.

Orders leave the system (export, Sync, cleanup, a deleted Page), so the totals are stored on their own and only
ever go up, in the same transaction as the confirmation. One confirmed section (a normal or a preorder part of a
customer's order) counts once; a customer counts once per Page however many orders they confirm (told apart by
phone number: the same name with another phone is another customer). The Bot Tester's orders are not counted.
"""
from __future__ import annotations

import hashlib
import hmac
from decimal import Decimal

from sqlalchemy.orm import Session

from app.core.settings import settings
from app.modules.customers.repositories import order_totals_repo as repo


def _customer_key(phone) -> str | None:
    """A keyed hash of the phone number (digits only, 01XXXXXXXXX): the number itself is not stored."""
    from app.modules.customers.services.order_sheet_export import phone_key
    key = phone_key(phone)
    if not key:
        return None
    return hmac.new(settings.SECRET_KEY.encode(), f"customer:{key}".encode(), hashlib.sha256).hexdigest()


def record_completed(db: Session, page_id, amount, phone=None) -> None:
    """Add one confirmed order worth `amount` (and its customer) to the Page and system totals. The caller commits."""
    repo.add_completed(db, page_id, Decimal(str(amount or 0)), _customer_key(phone))


def lifetime(db: Session) -> dict:
    """The whole system's totals, deleted Pages included."""
    s = repo.stats(db)
    return {"orders": int(s.get("orders_completed", 0)), "sales": float(s.get("sales_completed", 0)),
            "customers": int(s.get("customers_completed", 0))}


def backfill(db: Session) -> None:
    """Once, on the first start with this feature: count the confirmed orders still in the system. Orders that
    already left it cannot be recovered."""
    if repo.has_stats(db):
        return
    for page_id, amount, phone in repo.confirmed_for_backfill(db):
        record_completed(db, page_id, amount, phone)
    db.commit()
