"""Repository for adaptive-pipeline admin queries.

Isolates all DB access for tier/status counts, partial/failed product listings,
and reprocess selection so services stay free of raw SQLAlchemy. All queries
are scoped by page_id — Products live under Pages, not Customers.
"""
from __future__ import annotations

import uuid

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app import models


def counts_by_tier(db: Session, page_id: uuid.UUID | None = None) -> dict[str, int]:
    q = db.query(models.Product.normalization_tier, func.count(models.Product.id))
    if page_id is not None:
        q = q.filter(models.Product.page_id == page_id)
    q = q.group_by(models.Product.normalization_tier)
    return {(tier or "unclassified"): int(count) for tier, count in q.all()}


def counts_by_status(db: Session, page_id: uuid.UUID | None = None) -> dict[str, int]:
    q = db.query(models.Product.normalization_status, func.count(models.Product.id))
    if page_id is not None:
        q = q.filter(models.Product.page_id == page_id)
    q = q.group_by(models.Product.normalization_status)
    return {(status_ or "unprocessed"): int(count) for status_, count in q.all()}


ADAPTIVE_SORTS = {"updated_at": models.Product.updated_at, "product_name": models.Product.product_name,
                  "created_at": models.Product.created_at}


def list_products(
    db: Session,
    params,
    *,
    page_id: uuid.UUID | None,
    status: str | None,
    tier: str | None,
) -> tuple[list[models.Product], int]:
    """(one page of products, total): search name and category; sort updated_at (default, newest first),
    product_name, created_at."""
    from app.core.list_query import paginate, search, sorted_by  # noqa: PLC0415
    q = db.query(models.Product)
    if page_id is not None:
        q = q.filter(models.Product.page_id == page_id)
    if status == "unprocessed":
        q = q.filter(models.Product.normalization_status.is_(None))
    elif status is not None:
        q = q.filter(models.Product.normalization_status == status)
    if tier is not None:
        q = q.filter(models.Product.normalization_tier == tier)
    q = search(q, params.q, models.Product.product_name, models.Product.category)
    q = sorted_by(q, params, ADAPTIVE_SORTS, default="updated_at", tiebreak=models.Product.id)
    return paginate(q, params)


def select_for_reprocess(
    db: Session,
    *,
    page_id: uuid.UUID | None,
    product_ids: list[uuid.UUID] | None,
    status: str | None,
    tier: str | None,
    include_unprocessed: bool,
    limit: int,
) -> list[models.Product]:
    """Resolve a reprocess request into the actual product rows to run through
    the adaptive pipeline again. product_ids beats every other filter."""
    q = db.query(models.Product)
    if page_id is not None:
        q = q.filter(models.Product.page_id == page_id)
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
