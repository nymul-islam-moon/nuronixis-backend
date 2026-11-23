"""Shop owners' reviews of Nuronixis (one per Page)."""
import uuid
from typing import Optional

from sqlalchemy.orm import Session

from app import models

R = models.ShopReview


def list_all(db: Session) -> list[R]:
    return db.query(R).order_by(R.created_at.desc()).all()


def list_published(db: Session) -> list[R]:
    return db.query(R).filter(R.status == "published").order_by(R.published_at.desc(), R.created_at.desc()).all()


def get(db: Session, review_id: uuid.UUID) -> Optional[R]:
    return db.query(R).filter(R.id == review_id).first()


def for_page(db: Session, page_id: uuid.UUID) -> Optional[R]:
    return db.query(R).filter(R.page_id == page_id).first()


def photo_in_use(db: Session, name: str) -> bool:
    return db.query(R.id).filter(R.photo == name).first() is not None


def add(db: Session, row: R) -> R:
    db.add(row)
    db.flush()
    return row


def delete(db: Session, row: R) -> None:
    db.delete(row)
