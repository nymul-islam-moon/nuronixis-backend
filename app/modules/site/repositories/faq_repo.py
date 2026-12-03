"""The home page's FAQ rows."""
import uuid
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models

F = models.FaqItem


def list_all(db: Session) -> list[F]:
    return db.query(F).order_by(F.position, F.created_at).all()


def list_active(db: Session) -> list[F]:
    return db.query(F).filter(F.is_active.is_(True)).order_by(F.position, F.created_at).all()


def get(db: Session, faq_id: uuid.UUID) -> Optional[F]:
    return db.query(F).filter(F.id == faq_id).first()


def count(db: Session) -> int:
    return db.query(func.count(F.id)).scalar() or 0


def next_position(db: Session) -> int:
    top = db.query(func.max(F.position)).scalar()
    return 0 if top is None else top + 1


def add(db: Session, row: F) -> F:
    db.add(row)
    db.flush()
    return row


def delete(db: Session, row: F) -> None:
    db.delete(row)
