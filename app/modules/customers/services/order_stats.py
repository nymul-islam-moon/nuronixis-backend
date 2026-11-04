"""Order counts the admin panel shows for a page."""
from sqlalchemy.orm import Session

from app.modules.customers.repositories import orders_repo


def status_counts(db: Session, page_id) -> dict:
    """{order status: how many} for one page."""
    return orders_repo.status_counts_for_page(db, page_id)
