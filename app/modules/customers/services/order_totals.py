"""Lifetime count of confirmed orders: per Page and for the whole system.

Orders leave the system (export, Sync, cleanup, a deleted Page), so the totals are stored on their own and only
ever go up, in the same transaction as the confirmation. One confirmed section (a normal or a preorder part of a
customer's order) counts once. The Bot Tester's orders are not counted.
"""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app import models

ORDERS, SALES = "orders_completed", "sales_completed"


def record_completed(db: Session, page_id, amount) -> None:
    """Add one confirmed order worth `amount` to the Page and system totals. The caller commits."""
    amount = Decimal(str(amount or 0))
    P = models.Page
    db.query(P).filter(P.id == page_id).update(
        {P.orders_completed: P.orders_completed + 1, P.sales_completed: P.sales_completed + amount},
        synchronize_session=False)
    for key, inc in ((ORDERS, 1), (SALES, amount)):
        db.execute(insert(models.SystemStat).values(key=key, value=inc).on_conflict_do_update(
            index_elements=["key"], set_={"value": models.SystemStat.value + inc}))


def lifetime(db: Session) -> dict:
    """{"orders": int, "sales": float} for the whole system, deleted Pages included."""
    rows = {r.key: r.value for r in db.query(models.SystemStat).all()}
    return {"orders": int(rows.get(ORDERS, 0)), "sales": float(rows.get(SALES, 0))}
