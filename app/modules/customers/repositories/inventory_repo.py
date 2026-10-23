"""Repository layer for inventory service — raw SQL only, no commits.

Every query previously written inline inside `services/inventory.py` lives here.
The service owns transaction boundaries (`db.commit()` / `db.rollback()`); this
module never commits.
"""
from typing import Optional
from sqlalchemy.orm import Session

from app import models


def get_product(db: Session, product_id: str) -> Optional[models.Product]:
    """Fetch a product by id without locking."""
    return (
        db.query(models.Product)
        .filter(models.Product.id == product_id)
        .first()
    )


def get_product_for_update(db: Session, product_id: str) -> Optional[models.Product]:
    """Fetch a product with an exclusive row-level lock (SELECT ... FOR UPDATE)."""
    return (
        db.query(models.Product)
        .filter(models.Product.id == product_id)
        .with_for_update()
        .first()
    )


def update_stock_with_version(
    db: Session,
    product_id: str,
    expected_version: int,
    new_stock: int,
    new_version: int,
) -> int:
    """Optimistic UPDATE guarded by version. Returns rows affected (0 or 1).

    Does NOT commit — caller controls the transaction.
    """
    return (
        db.query(models.Product)
        .filter(
            models.Product.id == product_id,
            models.Product.version == expected_version,
        )
        .update({
            models.Product.stock: new_stock,
            models.Product.version: new_version,
        })
    )


def list_products_by_page(
    db: Session,
    page_id: str,
    limit: int = 100,
):
    """List products for a page, most-recently-created first."""
    return (
        db.query(models.Product)
        .filter(models.Product.page_id == page_id)
        .order_by(models.Product.created_at.desc())
        .limit(limit)
        .all()
    )
