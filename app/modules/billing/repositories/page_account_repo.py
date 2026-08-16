import uuid
from typing import List, Optional
from sqlalchemy.orm import Session
from app import models


def get_by_page_id(db: Session, page_id: uuid.UUID) -> Optional[models.PageAccount]:
    return (db.query(models.PageAccount)
            .filter(models.PageAccount.page_id == page_id).first())


def list_all(db: Session) -> List[models.PageAccount]:
    """Every PageAccount row. Used by the daily server-status sweep (S6.M1)."""
    return db.query(models.PageAccount).all()


def get_or_create(db: Session, page_id: uuid.UUID) -> models.PageAccount:
    row = get_by_page_id(db, page_id)
    if row:
        return row
    row = models.PageAccount(page_id=page_id)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def save(db: Session, acc: models.PageAccount) -> models.PageAccount:
    db.commit()
    db.refresh(acc)
    return acc


def decrement_message(db: Session, page_id: uuid.UUID) -> Optional[models.PageAccount]:
    """Atomically decrement messages_remaining by 1 if > 0. Returns the row."""
    acc = get_by_page_id(db, page_id)
    if acc is None:
        return None
    if acc.messages_remaining <= 0:
        return acc
    acc.messages_remaining -= 1
    if acc.messages_remaining == 0 and acc.messages_depleted_at is None:
        from datetime import datetime
        acc.messages_depleted_at = datetime.utcnow()
        if acc.catalog_status == "active":
            acc.catalog_status = "messages_depleted"
    db.commit()
    db.refresh(acc)
    return acc
