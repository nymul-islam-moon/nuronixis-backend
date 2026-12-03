"""Repository for AccountDeletionRequest (one row per Page)."""
from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy.orm import Session

from app import models

R = models.AccountDeletionRequest


def get_by_page(db: Session, page_id: uuid.UUID) -> Optional[R]:
    return db.query(R).filter(R.page_id == page_id).first()


def get_by_id(db: Session, request_id: uuid.UUID) -> Optional[R]:
    return db.query(R).filter(R.id == request_id).first()


def add(db: Session, row: R) -> None:
    db.add(row)


def delete(db: Session, row: R) -> None:
    db.delete(row)


DELETION_SORTS = {"requested_at": R.requested_at, "status": R.status, "decided_at": R.decided_at}


def list_with_pages_page(db: Session, params, status: Optional[str] = None):
    """(one page of (request, page name, page username), total), newest request first."""
    from app.core.list_query import paginate, search, sorted_by  # noqa: PLC0415
    q = (db.query(R, models.Page.page_name, models.Page.page_username)
         .join(models.Page, models.Page.id == R.page_id))
    if status and status != "all":
        q = q.filter(R.status == status)
    q = search(q, params.q, models.Page.page_name, models.Page.page_username)
    q = sorted_by(q, params, DELETION_SORTS, default="requested_at", tiebreak=R.id)
    return paginate(q, params)


def pending_count(db: Session) -> int:
    return db.query(R).filter(R.status == "pending").count()
