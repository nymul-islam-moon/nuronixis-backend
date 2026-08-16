"""Product service — cross-module read helpers so other modules never
import from modules.catalog.repositories directly (module-boundary rule 2)."""
import uuid
from sqlalchemy.orm import Session
from app.modules.catalog.repositories import product_repo


def count_products_for_page(db: Session, page_id: uuid.UUID) -> int:
    return product_repo.count_for_page(db, page_id)
