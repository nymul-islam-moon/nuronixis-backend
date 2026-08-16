"""Repository for the Product model.

Products belong to a single Page. Add page-scoped query methods here and
migrate call sites over from ad-hoc db.query() as each site is touched.
"""
from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app import models


def count_for_page(db: Session, page_id: uuid.UUID) -> int:
    return (
        db.query(models.Product)
        .filter(models.Product.page_id == page_id)
        .count()
    )


def get_by_id_for_page(db: Session, product_id: uuid.UUID, page_id: uuid.UUID) -> models.Product | None:
    return (
        db.query(models.Product)
        .filter(models.Product.id == product_id, models.Product.page_id == page_id)
        .first()
    )


def delete_with_upload_cleanup(db: Session, product_id: uuid.UUID, page_id: uuid.UUID) -> str | None:
    """Delete a product and its linked ProductUpload record. Returns product_name or None if not found."""
    product = get_by_id_for_page(db, product_id, page_id)
    if not product:
        return None
    name = product.product_name
    # Clean up the linked ProductUpload if one exists
    upload = (
        db.query(models.ProductUpload)
        .filter(models.ProductUpload.final_product_id == product_id)
        .first()
    )
    if upload:
        db.delete(upload)
    db.delete(product)
    db.commit()
    return name
