"""Repository for StockRequest — one row per (page, product) that tracks
customers waiting for an out-of-stock item. See models.StockRequest."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Sequence

from sqlalchemy import desc
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app import models


_MAX_RESOLVED_ROWS_PER_PAGE = 7


def get_by_page_product(
    db: Session, page_id: uuid.UUID, product_id: uuid.UUID
) -> models.StockRequest | None:
    return (
        db.query(models.StockRequest)
        .filter(
            models.StockRequest.page_id == page_id,
            models.StockRequest.product_id == product_id,
        )
        .one_or_none()
    )


def upsert_waiter(
    db: Session, page_id: uuid.UUID, product_id: uuid.UUID, psid: str
) -> models.StockRequest:
    """Append `psid` to the waiting list. Creates the row on first ask.
    Second+ asks from the same PSID are deduped (no duplicate entries)."""
    row = get_by_page_product(db, page_id, product_id)
    now = datetime.utcnow()
    if row is None:
        row = models.StockRequest(
            page_id=page_id,
            product_id=product_id,
            waiting_psids=[psid],
            status="pending",
            first_asked_at=now,
            last_asked_at=now,
        )
        db.add(row)
    else:
        # Re-open a resolved row if a new ask comes in for an item that
        # went out-of-stock again.
        if row.status == "resolved":
            row.status = "pending"
            row.waiting_psids = [psid]
            row.first_asked_at = now
            row.resolved_at = None
        else:
            psids = list(row.waiting_psids or [])
            if psid not in psids:
                psids.append(psid)
                row.waiting_psids = psids
                flag_modified(row, "waiting_psids")
        row.last_asked_at = now
    db.commit()
    db.refresh(row)
    return row


def list_pending_for_page(
    db: Session, page_id: uuid.UUID
) -> Sequence[models.StockRequest]:
    return (
        db.query(models.StockRequest)
        .filter(
            models.StockRequest.page_id == page_id,
            models.StockRequest.status == "pending",
        )
        .order_by(desc(models.StockRequest.last_asked_at))
        .all()
    )


def list_all_for_page(
    db: Session, page_id: uuid.UUID
) -> Sequence[models.StockRequest]:
    return (
        db.query(models.StockRequest)
        .filter(models.StockRequest.page_id == page_id)
        .order_by(desc(models.StockRequest.last_asked_at))
        .all()
    )


def mark_resolved(db: Session, row: models.StockRequest) -> None:
    row.status = "resolved"
    row.resolved_at = datetime.utcnow()
    db.commit()


def delete(db: Session, row: models.StockRequest) -> None:
    db.delete(row)
    db.commit()


def prune_resolved(db: Session, page_id: uuid.UUID) -> int:
    """Keep the 7 most-recent resolved rows per page; delete older. Returns
    the count deleted. Called after each resolve so the tail stays bounded."""
    resolved = (
        db.query(models.StockRequest)
        .filter(
            models.StockRequest.page_id == page_id,
            models.StockRequest.status == "resolved",
        )
        .order_by(desc(models.StockRequest.resolved_at))
        .all()
    )
    to_delete = resolved[_MAX_RESOLVED_ROWS_PER_PAGE:]
    for r in to_delete:
        db.delete(r)
    if to_delete:
        db.commit()
    return len(to_delete)
