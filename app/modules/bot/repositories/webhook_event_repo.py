"""Repository for WebhookEvent — admin views this to audit inbound
webhook traffic. Bot ingest writes events; admin router reads them."""
import uuid
from typing import Optional
from sqlalchemy import func
from sqlalchemy.orm import Session
from app import models


def get_by_id(db: Session, event_id: uuid.UUID) -> Optional[models.WebhookEvent]:
    return (
        db.query(models.WebhookEvent)
        .filter(models.WebhookEvent.id == event_id)
        .first()
    )


def delete_for_sender(db: Session, meta_page_id: str, psid: str) -> int:
    """Delete every audit row a customer produced on one page."""
    return (
        db.query(models.WebhookEvent)
        .filter(models.WebhookEvent.page_id == meta_page_id,
                models.WebhookEvent.sender_psid == psid)
        .delete(synchronize_session=False)
    )


def list_paginated(
    db: Session,
    page_id: Optional[str] = None,
    status_filter: Optional[str] = None,
    offset: int = 0,
    limit: int = 50,
) -> tuple[list[models.WebhookEvent], int]:
    """Return (events, total_count) filtered by page_id and status."""
    q = db.query(models.WebhookEvent)
    if page_id:
        q = q.filter(models.WebhookEvent.page_id == page_id)
    if status_filter:
        q = q.filter(models.WebhookEvent.status == status_filter)
    total = q.count()
    events = q.order_by(models.WebhookEvent.created_at.desc()).offset(offset).limit(limit).all()
    return events, total


def delete_created_before(db: Session, cutoff) -> int:
    """Bulk-delete audit rows (and the message text they hold) older than
    `cutoff`. Returns the number of rows removed; caller commits."""
    return (
        db.query(models.WebhookEvent)
        .filter(models.WebhookEvent.created_at < cutoff)
        .delete(synchronize_session=False)
    )


def delete_for_page(db: Session, meta_page_id: str) -> int:
    """Bulk-delete every audit row (and the message text it holds) of one page.
    `webhook_events.page_id` is the Meta page id, with no foreign key, so a page
    delete never reaches it by cascade. Caller commits."""
    return (
        db.query(models.WebhookEvent)
        .filter(models.WebhookEvent.page_id == str(meta_page_id))
        .delete(synchronize_session=False)
    )


def oldest_created_at(db: Session):
    """When the oldest webhook record was stored (None when there is none)."""
    return db.query(func.min(models.WebhookEvent.created_at)).scalar()
