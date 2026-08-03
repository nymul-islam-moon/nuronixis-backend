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
