"""Repository for the lifetime totals of confirmed orders (Page columns and the system_stats rows)."""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app import models

TEST_PSID_LIKE = "test-%"          # the Bot Tester's customers


def _add_stat(db: Session, key: str, amount) -> None:
    db.execute(insert(models.SystemStat).values(key=key, value=amount).on_conflict_do_update(
        index_elements=["key"], set_={"value": models.SystemStat.value + amount}))


def add_completed(db: Session, page_id, amount: Decimal, customer_key: str | None) -> None:
    """One more confirmed order for the Page and the system; one more customer when this key is new for the Page."""
    P = models.Page
    new_customer = False
    if customer_key:
        res = db.execute(insert(models.PageCustomer).values(page_id=page_id, key=customer_key)
                         .on_conflict_do_nothing().returning(models.PageCustomer.key))
        new_customer = res.first() is not None             # nothing comes back when the customer was already counted
    db.query(P).filter(P.id == page_id).update(
        {P.orders_completed: P.orders_completed + 1, P.sales_completed: P.sales_completed + amount,
         P.customers_completed: P.customers_completed + (1 if new_customer else 0)}, synchronize_session=False)
    _add_stat(db, "orders_completed", 1)
    _add_stat(db, "sales_completed", amount)
    _add_stat(db, "customers_completed", 1 if new_customer else 0)


def stats(db: Session) -> dict:
    return {r.key: r.value for r in db.query(models.SystemStat).all()}


def has_stats(db: Session) -> bool:
    return db.get(models.SystemStat, "orders_completed") is not None


def confirmed_for_backfill(db: Session) -> list:
    """(page id, section total, customer phone) of every real confirmed order section still in the system."""
    Od, G = models.Order, models.OrderGroup
    return (db.query(G.page_id, Od.total_price, G.customer_phone).join(G, G.id == Od.group_id)
            .filter(Od.status == "confirmed", ~G.psid.like(TEST_PSID_LIKE)).order_by(G.created_at.asc()).all())
