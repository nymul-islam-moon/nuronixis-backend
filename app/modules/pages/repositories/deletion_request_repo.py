"""Repository for AccountDeletionRequest (one row per Page)."""
from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy import func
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


DELETION_SORTS = {"requested_at": R.requested_at, "expires_at": R.expires_at}


def list_scheduled_page(db: Session, params):
    """(one page of (request, page name, page username), total): the scheduled deletions, soonest due first."""
    from app.core.list_query import paginate, search, sorted_by  # noqa: PLC0415
    q = (db.query(R, models.Page.page_name, models.Page.page_username)
         .join(models.Page, models.Page.id == R.page_id)
         .filter(R.status == "scheduled"))
    q = search(q, params.q, models.Page.page_name, models.Page.page_username)
    q = sorted_by(q, params, DELETION_SORTS, default="expires_at", default_order="asc", tiebreak=R.id)
    return paginate(q, params)


def scheduled_count(db: Session) -> int:
    return db.query(R).filter(R.status == "scheduled").count()


def list_due(db: Session, now) -> list[R]:
    """Scheduled removals whose time has come."""
    return db.query(R).filter(R.status == "scheduled", R.expires_at <= now).all()


def next_expiry(db: Session):
    """The soonest time a scheduled Page deletion is due (None when there is none)."""
    return db.query(func.min(R.expires_at)).filter(R.status == "scheduled").scalar()
