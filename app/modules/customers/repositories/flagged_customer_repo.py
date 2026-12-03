"""Repository for FlaggedCustomer rows: customers waiting for the Page owner (source "handoff")."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models

F = models.FlaggedCustomer


def get(db: Session, flag_id: uuid.UUID, page_id: uuid.UUID) -> Optional[F]:
    return db.query(F).filter(F.id == flag_id, F.page_id == page_id).first()


def get_for_psid(db: Session, page_id: uuid.UUID, psid: str) -> Optional[F]:
    return db.query(F).filter(F.page_id == page_id, F.psid == psid).first()


def get_active_for_psid(db: Session, page_id: uuid.UUID, psid: str, now: datetime) -> Optional[F]:
    return db.query(F).filter(F.page_id == page_id, F.psid == psid, F.ends_at > now).first()


def add(db: Session, row: F) -> F:
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def delete(db: Session, row: F) -> None:
    db.delete(row)
    db.commit()


def delete_expired(db: Session, now: datetime) -> int:
    """Delete ended waits. Caller commits."""
    return db.query(F).filter(F.ends_at <= now).delete(synchronize_session=False)


def list_handoffs(db: Session, page_id: uuid.UUID, now: datetime) -> list[F]:
    """Customers waiting for an expert on this Page, longest waiting first."""
    return (db.query(F).filter(F.page_id == page_id, F.source == "handoff", F.ends_at > now)
            .order_by(F.flagged_at.asc()).all())


def next_end(db: Session):
    """The soonest end of a wait (None when there is none)."""
    return db.query(func.min(F.ends_at)).scalar()
