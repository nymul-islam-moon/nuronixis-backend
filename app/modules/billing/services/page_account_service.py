"""Page-account read helpers.

Subscription state / lifecycle transitions live in subscription_service +
subscription_lifecycle_service. This module is just a thin read layer.
"""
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
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Page not found"
        )
    return page_account_repo.get_or_create(db, page_id)


def get_for_page(db: Session, page_id: uuid.UUID) -> Optional[models.PageAccount]:
    """Fast lookup for other modules (rule-2 boundary). Returns None if
    the page has no PageAccount row yet."""
    return page_account_repo.get_by_page_id(db, page_id)


def product_slots_available(db: Session, page_id: uuid.UUID, delta: int = 1) -> tuple[bool, int, int]:
    """S6 product-slot cap check for the catalog upload/enrichment gates.

    Returns (ok, remaining, purchased). `ok` is True if the page can consume
    `delta` more slots without exceeding its BundlePack allocation. Callers
    on the upload/submit path may want to count pending queue rows too — this
    helper only compares slots_used vs slots_purchased against the current
    live-product count.
    """
    acc = page_account_repo.get_by_page_id(db, page_id)
    if acc is None:
        return (False, 0, 0)
    remaining = max(0, acc.product_slots_purchased - acc.product_slots_used)
    return (remaining >= delta, remaining, acc.product_slots_purchased)


def consume_product_slot(db: Session, page_id: uuid.UUID) -> Optional[models.PageAccount]:
    """S6 product-slot cap enforcement — atomic slot consume on new-Product
    creation. Returns the updated PageAccount on success, None if the cap
    was already reached (caller must abort the Product insert)."""
    return page_account_repo.increment_product_slots_used(db, page_id)


def release_product_slot(db: Session, page_id: uuid.UUID, count: int = 1) -> None:
    """S6 slot-cap accounting — decrement `product_slots_used` after live
    product delete(s). Clamped at zero so accidental double-frees can't drive
    the counter negative. Silent no-op if the page has no account row."""
    if count <= 0:
        return
    acc = page_account_repo.get_by_page_id(db, page_id)
    if acc is None:
        return
    acc.product_slots_used = max(0, acc.product_slots_used - count)
    page_account_repo.save(db, acc)


def as_out_dict(acc: models.PageAccount, db: Optional[Session] = None) -> dict:
    """Enrich the ORM row with computed product_slots_remaining and, when a
    Session is passed, subscription-summary fields (BundlePack code / name
    and remaining grace days)."""
    from app.core import global_config           # local import → avoids cycle at module load
    remaining = max(0, acc.product_slots_purchased - acc.product_slots_used)
    pack_code = pack_name = None
    grace_days = None
    if db is not None:
        if acc.bundle_pack_id and acc.bundle_pack is not None:
            pack_code = acc.bundle_pack.code
            pack_name = acc.bundle_pack.name
        if acc.subscription_state == "grace" and acc.grace_started_at:
            window = global_config.grace_period_days(db)
            elapsed = (datetime.utcnow() - acc.grace_started_at).days
            grace_days = max(0, window - elapsed)
    return {
        "id": acc.id,
        "page_id": acc.page_id,
        "server_paid_until": acc.server_paid_until,
        "product_slots_purchased": acc.product_slots_purchased,
        "product_slots_used": acc.product_slots_used,
        "product_slots_remaining": remaining,
        "messages_remaining": acc.messages_remaining,
        "messages_depleted_at": acc.messages_depleted_at,
        "catalog_status": acc.catalog_status,
        "bundle_pack_id": acc.bundle_pack_id,
        "bundle_pack_code": pack_code,
        "bundle_pack_name": pack_name,
        "subscription_state": acc.subscription_state,
        "selected_products": acc.selected_products,
        "grace_started_at": acc.grace_started_at,
        "grace_days_remaining": grace_days,
        "created_at": acc.created_at,
        "updated_at": acc.updated_at,
    }
