"""Erase everything stored about one customer (page + PSID).

Used by the customer's own "DELETE MY DATA" Messenger command and by the
admin erase endpoint. Orders go through order_review.delete_order so stock
reserved by unconfirmed sections is released, exactly like an owner delete.
"""
from sqlalchemy.orm import Session

from app import models
from app.integrations import order_lookup_cache
from app.modules.bot.services import customer_data_service
from app.modules.catalog.services import stock_service
from app.modules.customers.repositories import customer_checkout_info_repo, orders_repo
from app.modules.customers.services import order_review


def erase_customer(db: Session, page: models.Page, psid: str) -> dict:
    order_ids = orders_repo.list_order_ids_for_psid(db, page.id, psid)
    orders_deleted = sum(1 for oid in order_ids if order_review.delete_order(db, oid, page.id))
    orders_repo.delete_empty_groups_for_psid(db, page.id, psid)
    checkout = customer_checkout_info_repo.delete_for_psid(db, page.id, psid)
    waiting = stock_service.remove_waiting_customer(db, page.id, psid)
    convo = customer_data_service.erase_conversation_data(db, page, psid)
    db.commit()
    order_lookup_cache.invalidate_for_psid(page.id, psid)
    return {"orders": orders_deleted, "checkout_info": checkout,
            "stock_waiting_lists": waiting, **convo}
