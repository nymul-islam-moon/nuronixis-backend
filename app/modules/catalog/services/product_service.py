"""Product service — cross-module read helpers so other modules never
import from modules.catalog.repositories directly (module-boundary rule 2)."""
import uuid
from sqlalchemy.orm import Session
from app import models
from app.modules.catalog.repositories import product_repo


def count_products_for_page(db: Session, page_id: uuid.UUID) -> int:
    return product_repo.count_for_page(db, page_id)


def list_page_products(
    db: Session,
    page_id: uuid.UUID,
    offset: int = 0,
    limit: int = 20,
    only_ok: bool = False,
) -> list[models.Product]:
    """List products for a page (newest first). If only_ok, restrict to
    normalization_status == 'ok' (the page-owner view)."""
    return product_repo.list_for_page(db, page_id, offset=offset, limit=limit, only_ok=only_ok)


def list_all_page_products(db: Session, page_id: uuid.UUID) -> list[models.Product]:
    """Return every product for a page (used by admin cost summary)."""
    return product_repo.list_all_for_page(db, page_id)


def get_page_product(
    db: Session, product_id: uuid.UUID, page_id: uuid.UUID
) -> models.Product | None:
    return product_repo.get_by_id_for_page(db, product_id, page_id)


def list_distinct_categories_for_page(
    db: Session, page_id: uuid.UUID
) -> list[str | None]:
    """Distinct category values present on the page's products."""
    return product_repo.list_distinct_categories_for_page(db, page_id)


def list_products_by_category(
    db: Session,
    page_id: uuid.UUID,
    category: str,
    limit: int = 6,
) -> list[models.Product]:
    """Highest-stock-first products in a specific category on a page."""
    return product_repo.list_by_category_for_page(db, page_id, category, limit=limit)
