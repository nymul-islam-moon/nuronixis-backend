import uuid
from datetime import datetime
from typing import List, Optional
from sqlalchemy.orm import Session
from app import models


def get_by_id(db: Session, sub_id: uuid.UUID) -> Optional[models.LLMSubscription]:
    return db.query(models.LLMSubscription).filter(models.LLMSubscription.id == sub_id).first()


def list_all(db: Session, status: Optional[str] = None,
             page_id: Optional[uuid.UUID] = None,
             offset: int = 0, limit: int = 100) -> List[models.LLMSubscription]:
    q = db.query(models.LLMSubscription)
    if status:
        q = q.filter(models.LLMSubscription.status == status)
    if page_id:
        q = q.filter(models.LLMSubscription.page_id == page_id)
    return q.order_by(models.LLMSubscription.created_at.desc()).offset(offset).limit(limit).all()


def list_by_page(db: Session, page_id: uuid.UUID) -> List[models.LLMSubscription]:
    return (
        db.query(models.LLMSubscription)
        .filter(models.LLMSubscription.page_id == page_id)
        .order_by(models.LLMSubscription.starts_at.asc())
        .all()
    )


def active_for_page(db: Session, page_id: uuid.UUID) -> Optional[models.LLMSubscription]:
    return (
        db.query(models.LLMSubscription)
        .filter(
            models.LLMSubscription.page_id == page_id,
            models.LLMSubscription.status == "active",
            models.LLMSubscription.remaining_days > 0,
        )
        .first()
    )


def next_queued_for_page(db: Session, page_id: uuid.UUID) -> Optional[models.LLMSubscription]:
    """Return the earliest queued subscription for the page."""
    return (
        db.query(models.LLMSubscription)
        .filter(
            models.LLMSubscription.page_id == page_id,
            models.LLMSubscription.status == "queued",
        )
        .order_by(models.LLMSubscription.starts_at.asc(), models.LLMSubscription.created_at.asc())
        .first()
    )


def list_active_with_llm_on(db: Session) -> List[models.LLMSubscription]:
    """All active subscriptions whose page has llm_enabled=True — these get decremented at midnight."""
    return (
        db.query(models.LLMSubscription)
        .join(models.Page, models.LLMSubscription.page_id == models.Page.id)
        .filter(
            models.LLMSubscription.status == "active",
            models.LLMSubscription.remaining_days > 0,
            models.Page.llm_enabled == True,
        )
        .all()
    )


def list_queued_due(db: Session, now: datetime) -> List[models.LLMSubscription]:
    """Queued subscriptions whose starts_at has arrived — ready to activate."""
    return (
        db.query(models.LLMSubscription)
        .filter(
            models.LLMSubscription.status == "queued",
            models.LLMSubscription.starts_at <= now,
        )
        .order_by(models.LLMSubscription.starts_at.asc())
        .all()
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


def delete_by_pages(db: Session, page_ids: List[uuid.UUID]) -> int:
    if not page_ids:
        return 0
    n = (
        db.query(models.LLMSubscription)
        .filter(models.LLMSubscription.page_id.in_(page_ids))
        .delete(synchronize_session=False)
    )
    db.commit()
    return n
