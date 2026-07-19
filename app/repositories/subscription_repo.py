from datetime import datetime
from typing import List, Optional
from sqlalchemy.orm import Session
from app import models


def get_by_id(db: Session, sub_id: int) -> Optional[models.LLMSubscription]:
    return db.query(models.LLMSubscription).filter(models.LLMSubscription.id == sub_id).first()


def list_all(db: Session, status: Optional[str] = None, page_id: Optional[int] = None,
             offset: int = 0, limit: int = 100) -> List[models.LLMSubscription]:
    q = db.query(models.LLMSubscription)
    if status:
        q = q.filter(models.LLMSubscription.status == status)
    if page_id:
        q = q.filter(models.LLMSubscription.page_id == page_id)
    return q.order_by(models.LLMSubscription.created_at.desc()).offset(offset).limit(limit).all()


def list_by_page(db: Session, page_id: int) -> List[models.LLMSubscription]:
    return (
        db.query(models.LLMSubscription)
        .filter(models.LLMSubscription.page_id == page_id)
        .order_by(models.LLMSubscription.created_at.desc())
        .all()
    )


def active_for_page(db: Session, page_id: int) -> Optional[models.LLMSubscription]:
    return (
        db.query(models.LLMSubscription)
        .filter(
            models.LLMSubscription.page_id == page_id,
            models.LLMSubscription.status == "active",
            models.LLMSubscription.expires_at > datetime.utcnow(),
        )
        .first()
    )


def create(db: Session, sub: models.LLMSubscription) -> models.LLMSubscription:
    db.add(sub)
    db.commit()
    db.refresh(sub)
    return sub


def update(db: Session, sub: models.LLMSubscription, changes: dict) -> models.LLMSubscription:
    for k, v in changes.items():
        setattr(sub, k, v)
    db.commit()
    db.refresh(sub)
    return sub


def list_due_expiration(db: Session) -> List[models.LLMSubscription]:
    return (
        db.query(models.LLMSubscription)
        .filter(
            models.LLMSubscription.status == "active",
            models.LLMSubscription.expires_at <= datetime.utcnow(),
        )
        .all()
    )
