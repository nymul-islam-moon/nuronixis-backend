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


def list_with_pages(db: Session) -> list[tuple]:
    return (db.query(R, models.Page.page_name, models.Page.page_username)
            .join(models.Page, models.Page.id == R.page_id)
            .order_by(R.requested_at.desc()).all())


def list_due(db: Session, now) -> list[R]:
    """Scheduled removals whose time has come."""
    return db.query(R).filter(R.status == "scheduled", R.expires_at <= now).all()


def next_expiry(db: Session):
    """The soonest time a scheduled Page deletion is due (None when there is none)."""
    return db.query(func.min(R.expires_at)).filter(R.status == "scheduled").scalar()
