"""Saved checkout-form info (customer_checkout_info), as seen from other modules."""
from sqlalchemy.orm import Session

from app.modules.customers.repositories import customer_checkout_info_repo


def delete_by_psid_like(db: Session, psid_like: str) -> int:
    """Delete saved checkout rows whose psid matches a LIKE pattern. The Bot
    Tester uses it to remove its test customers. Caller commits."""
    return customer_checkout_info_repo.delete_by_psid_like(db, psid_like)
