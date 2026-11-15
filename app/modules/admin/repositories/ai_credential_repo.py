"""Repository for the AI API keys (`ai_credentials`)."""
from __future__ import annotations

import uuid
from typing import List, Optional

from sqlalchemy.orm import Session

from app import models

C = models.AiCredential


def list_all(db: Session) -> List[C]:
    return db.query(C).order_by(C.created_at.asc()).all()


def get(db: Session, credential_id: uuid.UUID) -> Optional[C]:
    return db.query(C).filter(C.id == credential_id).first()


def get_active(db: Session) -> Optional[C]:
    return db.query(C).filter(C.is_active.is_(True)).first()


def count(db: Session) -> int:
    return db.query(C).count()


def add(db: Session, row: C) -> None:
    db.add(row)


def delete(db: Session, row: C) -> None:
    db.delete(row)


def clear_active(db: Session) -> None:
    """Switch every key off (done before one is switched on: only one row may be active)."""
    db.query(C).filter(C.is_active.is_(True)).update({C.is_active: False}, synchronize_session=False)
    db.flush()
