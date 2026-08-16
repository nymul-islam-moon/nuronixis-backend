"""Page-account read + light state helpers. Purchases live in purchase_service."""
import uuid
from datetime import datetime
from typing import Optional
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import models
from app.modules.billing.repositories import page_account_repo
from app.modules.pages.services import page_service


def get_or_ensure(db: Session, page_id: uuid.UUID) -> models.PageAccount:
    """Ensure a page has an account row (created empty at first access)."""
    if not page_service.get_page(db, page_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    return page_account_repo.get_or_create(db, page_id)


def refresh_status(acc: models.PageAccount) -> models.PageAccount:
    """Recompute server_status (active | grace | lapsed) from server_paid_until.
    Grace window: 1-30 days past. Beyond 30 days → lapsed.
    Does NOT commit — caller commits."""
    if acc.server_paid_until is None:
        acc.server_status = "lapsed"
        return acc
    now = datetime.utcnow()
    days_past = (now - acc.server_paid_until).days
    if days_past <= 0:
        acc.server_status = "active"
    elif days_past <= 30:
        acc.server_status = "grace"
    else:
        acc.server_status = "lapsed"
    return acc


def as_out_dict(acc: models.PageAccount) -> dict:
    """Enrich the ORM row with computed product_slots_remaining."""
    remaining = max(0, acc.product_slots_purchased - acc.product_slots_used)
    return {
        "id": acc.id,
        "page_id": acc.page_id,
        "server_tier_id": acc.server_tier_id,
        "server_paid_until": acc.server_paid_until,
        "server_status": acc.server_status,
        "product_slots_purchased": acc.product_slots_purchased,
        "product_slots_used": acc.product_slots_used,
        "product_slots_remaining": remaining,
        "messages_remaining": acc.messages_remaining,
        "messages_depleted_at": acc.messages_depleted_at,
        "catalog_status": acc.catalog_status,
        "created_at": acc.created_at,
        "updated_at": acc.updated_at,
    }
