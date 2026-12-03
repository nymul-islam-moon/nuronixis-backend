"""Finding a customer's orders: the lookups the Messenger flow needs, kept behind one service."""
from sqlalchemy.orm import Session

from app.modules.customers.repositories import orders_repo


def txn_used_by_other(*args, **kwargs):
    return orders_repo.txn_used_by_other(*args, **kwargs)


def latest_order_section(db: Session, page_id, psid: str):
    """Primary section of the customer's most recent order on this Page, or None (the AI's context
    and its "order status" answer)."""
    return orders_repo.find_recent_section_by_psid(db, page_id, psid)


def find_recent_section_by_psid(db: Session, page_id, psid: str):
    return orders_repo.find_recent_section_by_psid(db, page_id, psid)


def find_section_by_code_or_phone(db: Session, page_id, psid: str, token: str):
    return orders_repo.find_section_by_code_or_phone(db, page_id, psid, token)


def find_group_awaiting_payment_correction(db: Session, page_id, psid: str):
    return orders_repo.find_group_awaiting_payment_correction(db, page_id, psid)


def find_group_by_txn(db: Session, page_id, psid: str, transaction_id: str):
    return orders_repo.find_group_by_txn(db, page_id, psid, transaction_id)
