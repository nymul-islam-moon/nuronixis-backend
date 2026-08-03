"""Repository for the Product model.

Product queries are still scattered across ingest / search / messenger /
inventory / router.page because those modules pre-date this repo and each
has a very specific access pattern (semantic search, bulk upload,
inventory sweeps, cart matching). This repo is the seed for consolidating
them — add methods here first, then migrate call sites in follow-up work.
"""
from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app import models


def count_for_customer(db: Session, customer_id: uuid.UUID) -> int:
    return (
        db.query(models.Product)
        .filter(models.Product.customer_id == customer_id)
        .count()
    )
