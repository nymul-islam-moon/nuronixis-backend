"""Repository for FlaggedCustomer (the Page owner's fake-order flags)."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app import models

F = models.FlaggedCustomer


def get(db: Session, flag_id: uuid.UUID, page_id: uuid.UUID) -> Optional[F]:
    return db.query(F).filter(F.id == flag_id, F.page_id == page_id).first()


def get_for_psid(db: Session, page_id: uuid.UUID, psid: str) -> Optional[F]:
    return db.query(F).filter(F.page_id == page_id, F.psid == psid).first()


def get_active_for_psid(db: Session, page_id: uuid.UUID, psid: str, now: datetime) -> Optional[F]:
    return db.query(F).filter(F.page_id == page_id, F.psid == psid, F.ends_at > now).first()


def get_active_by_phone_hashes(db: Session, page_id: uuid.UUID, hashes: list[str], now: datetime) -> Optional[F]:
    if not hashes:
        return None
    return (
        db.query(F)
        .filter(F.page_id == page_id, F.ends_at > now,
                or_(F.phone_hash.in_(hashes), F.payer_phone_hash.in_(hashes)))
        .order_by(F.ends_at.desc())
        .first()
    )


def list_active(db: Session, page_id: uuid.UUID, now: datetime) -> list[F]:
    return db.query(F).filter(F.page_id == page_id, F.ends_at > now).order_by(F.flagged_at.desc()).all()


def count_auto(db: Session, page_id: uuid.UUID, now: datetime) -> int:
    return db.query(F).filter(F.page_id == page_id, F.source == "auto", F.ends_at > now).count()


def mark_notice(db: Session, row: F, now: datetime) -> None:
    row.last_notice_at = now
    db.commit()


def add(db: Session, row: F) -> F:
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def delete(db: Session, row: F) -> None:
    db.delete(row)
    db.commit()


def count_attempt(db: Session, row: F, now: datetime) -> None:
    row.blocked_attempts = (row.blocked_attempts or 0) + 1
    row.last_blocked_at = now
    db.commit()


def delete_expired(db: Session, now: datetime) -> int:
    n = db.query(F).filter(F.ends_at <= now).delete(synchronize_session=False)
    db.commit()
    return n


def list_handoffs(db: Session, page_id: uuid.UUID, now: datetime) -> list[F]:
    """Customers waiting for an expert on this Page, longest waiting first."""
    return (db.query(F).filter(F.page_id == page_id, F.source == "handoff", F.ends_at > now)
            .order_by(F.flagged_at.asc()).all())


def add_handoff_log(db: Session, page_id: uuid.UUID, reason: str, question: str | None, now: datetime) -> None:
    db.add(models.HandoffLog(page_id=page_id, reason=reason, question=question, created_at=now))
    db.commit()


def list_handoff_log(db: Session, offset: int, limit: int) -> list:
    return (db.query(models.HandoffLog).order_by(models.HandoffLog.created_at.desc())
            .offset(offset).limit(limit).all())


def delete_old_handoff_log(db: Session, before: datetime) -> int:
    n = db.query(models.HandoffLog).filter(models.HandoffLog.created_at < before).delete(synchronize_session=False)
    db.commit()
    return n
