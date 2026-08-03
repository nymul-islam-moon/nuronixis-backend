"""Repository for adaptive-pipeline admin queries.

Isolates all DB access for tier/status counts, partial/failed product listings,
and reprocess selection so services stay free of raw SQLAlchemy.
"""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app import models


def counts_by_tier(db: Session, customer_id: uuid.UUID | None = None) -> dict[str, int]:
    q = db.query(models.Product.normalization_tier, func.count(models.Product.id))
    if customer_id is not None:
        q = q.filter(models.Product.customer_id == customer_id)
    q = q.group_by(models.Product.normalization_tier)
    return {(tier or "unclassified"): int(count) for tier, count in q.all()}


def counts_by_status(db: Session, customer_id: uuid.UUID | None = None) -> dict[str, int]:
    q = db.query(models.Product.normalization_status, func.count(models.Product.id))
    if customer_id is not None:
        q = q.filter(models.Product.customer_id == customer_id)
    q = q.group_by(models.Product.normalization_status)
    return {(status_ or "unprocessed"): int(count) for status_, count in q.all()}


def list_products(
    db: Session,
    *,
    customer_id: uuid.UUID | None,
    status: str | None,
    tier: str | None,
    offset: int,
    limit: int,
) -> tuple[list[models.Product], int]:
    q = db.query(models.Product)
    if customer_id is not None:
        q = q.filter(models.Product.customer_id == customer_id)
    if status == "unprocessed":
        q = q.filter(models.Product.normalization_status.is_(None))
    elif status is not None:
        q = q.filter(models.Product.normalization_status == status)
    if tier is not None:
        q = q.filter(models.Product.normalization_tier == tier)
    total = q.count()
    items = q.order_by(models.Product.updated_at.desc()).offset(offset).limit(limit).all()
    return items, total


def select_for_reprocess(
    db: Session,
    *,
    customer_id: uuid.UUID | None,
    product_ids: list[uuid.UUID] | None,
    status: str | None,
    tier: str | None,
    include_unprocessed: bool,
    limit: int,
) -> list[models.Product]:
    """Resolve a reprocess request into the actual product rows to run through
    the adaptive pipeline again. product_ids beats every other filter."""
    q = db.query(models.Product)
    if customer_id is not None:
        q = q.filter(models.Product.customer_id == customer_id)
    if product_ids:
        q = q.filter(models.Product.id.in_(product_ids))
    else:
        conditions = []
        if status is not None:
            conditions.append(models.Product.normalization_status == status)
        if include_unprocessed:
            conditions.append(models.Product.normalization_status.is_(None))
        if conditions:
            q = q.filter(or_(*conditions))
        if tier is not None:
            q = q.filter(models.Product.normalization_tier == tier)
    return q.limit(limit).all()


def product_to_prepared_row(product: models.Product) -> dict[str, Any]:
    """Rebuild the prepared-row dict shape the adaptive pipeline expects,
    starting from the persisted Product columns (so reprocess never has to
    go back to the original CSV)."""
    return {
        "product_name": product.product_name,
        "category": product.category,
        "description": product.description,
        "price": float(product.price) if product.price is not None else None,
        "stock": product.stock,
        "post_link": product.post_link,
        "attributes": dict(product.attributes) if isinstance(product.attributes, dict) else {},
    }
