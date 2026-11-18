"""Erase everything stored about one customer (page + PSID).

Used by the admin erase endpoint. Orders go through order_review.delete_order so stock
reserved by unconfirmed sections is released. The customer's rows in the super admin's Customers
sheet are removed too (the owner's own order sheet is the owner's records).
"""
from sqlalchemy.orm import Session

from app import models
from app.integrations import order_lookup_cache
from app.modules.bot.services import customer_data_service
from app.modules.catalog.services import stock_service
from app.modules.customers.repositories import orders_repo
from app.modules.customers.services import order_review


def erase_customer(db: Session, page: models.Page, psid: str, phones: list[str] | None = None) -> dict:
    """phones: the customer's phone numbers (for the Customers sheet); their orders' phones are added."""
    phones = list(phones or []) + orders_repo.phones_for_psid(db, page.id, psid)
    order_ids = orders_repo.list_order_ids_for_psid(db, page.id, psid)
    orders_deleted = sum(1 for oid in order_ids if order_review.delete_order(db, oid, page.id))
    orders_repo.delete_empty_groups_for_psid(db, page.id, psid)
    waiting = stock_service.remove_waiting_customer(db, page.id, psid)
    convo = customer_data_service.erase_conversation_data(db, page, psid)
    db.commit()
    order_lookup_cache.invalidate_for_psid(page.id, psid)
    from app.modules.customers.services import order_sheet_export
    sheet_rows = order_sheet_export.erase_customer_rows(db, phones)
    return {"orders": orders_deleted, "customers_sheet_rows": sheet_rows,
            "stock_waiting_lists": waiting, **convo}
