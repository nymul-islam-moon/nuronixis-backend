"""Reading a page's purchase history."""
import uuid

from sqlalchemy.orm import Session

from app.modules.billing.repositories import purchase_repo


def list_for_page(db: Session, page_id: uuid.UUID, offset: int = 0, limit: int = 100) -> list:
    return purchase_repo.list_for_page(db, page_id, offset=offset, limit=limit)
