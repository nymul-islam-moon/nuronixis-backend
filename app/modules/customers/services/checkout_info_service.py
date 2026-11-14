"""Saved checkout-form info (customer_checkout_info), as seen from other modules."""
from sqlalchemy.orm import Session

from app.modules.customers.repositories import customer_checkout_info_repo


def delete_by_psid_like(db: Session, psid_like: str) -> int:
    """Delete saved checkout rows whose psid matches a LIKE pattern. The Bot
    Tester uses it to remove its test customers. Caller commits."""
    return customer_checkout_info_repo.delete_by_psid_like(db, psid_like)


MAX_SAVED_PER_PAGE = 1000   # newest kept; the oldest go first. The policy and the panel state this number.


def remember_approved(db: Session, group, order_id) -> None:
    """The owner approved an order: remember the customer's details for next time,
    unless the Page switched that off. Keeps at most MAX_SAVED_PER_PAGE per Page
    (oldest removed). Caller owns the commit."""
    from app.modules.pages.services import business_profile_service
    if not business_profile_service.remembers_customers(db, group.page_id):
        return
    customer_checkout_info_repo.upsert_from_group(db, group, order_id)
    db.flush()
    customer_checkout_info_repo.trim_to(db, group.page_id, MAX_SAVED_PER_PAGE)


def get_for_psid(db, page_id, psid):
    """The saved checkout details of a returning customer, or None."""
    from app.modules.customers.repositories import customer_checkout_info_repo
    return customer_checkout_info_repo.get_for_psid(db, page_id, psid)
