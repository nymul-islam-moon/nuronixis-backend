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
from app.constants import SubscriptionState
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


def get_for_pages(db: Session, page_ids: list) -> dict:
    """{page id: PageAccount} for a page of Pages, in one query."""
    return page_account_repo.get_by_page_ids(db, page_ids)


def product_slots_used(db: Session, page_id: uuid.UUID) -> int:
    """Slots in use = products sent for review (submitted, processing, live
    or failed), each product with its variants counted once. Derived from the
    products themselves so the subscription page always matches the review
    cap; pending and rejected products hold no slot."""
    from app.modules.catalog.services import product_service  # local: avoids import cycle
    return product_service.count_slot_occupying_products(db, page_id)


def get_for_pages(db: Session, page_ids: list[uuid.UUID]) -> dict[uuid.UUID, models.PageAccount]:
    """get_for_page for many Pages in one query (for admin lists)."""
    return page_account_repo.get_by_page_ids(db, page_ids)


def product_slots_used_by_page(db: Session, page_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    """product_slots_used for many Pages in one query (Pages with none are left out)."""
    from app.modules.catalog.services import product_service  # local: avoids import cycle
    return product_service.count_slot_occupying_by_page(db, page_ids)


def as_out_dict(acc: models.PageAccount, db: Optional[Session] = None, slots_used: Optional[int] = None) -> dict:
    """Enrich the ORM row with product slot usage (counted from the page's
    products, see product_slots_used) and, when a Session is passed,
    subscription-summary fields (BundlePack code / name and remaining grace
    days)."""
    from app.core import global_config           # local import → avoids cycle at module load
    if slots_used is not None:
        used = slots_used                  # counted in bulk by the caller
    else:
        used = product_slots_used(db, acc.page_id) if db is not None else 0
    remaining = max(0, acc.product_slots_purchased - used)
    grace_days = None
    if db is not None and acc.subscription_state == SubscriptionState.GRACE and acc.grace_started_at:
        window = global_config.grace_period_days(db)
        elapsed = (datetime.utcnow() - acc.grace_started_at).days
        grace_days = max(0, window - elapsed)
    return {
        "id": acc.id,
        "page_id": acc.page_id,
        "server_paid_until": acc.server_paid_until,
        "product_slots_purchased": acc.product_slots_purchased,
        "product_slots_used": used,
        "product_slots_remaining": remaining,
        "messages_remaining": acc.messages_remaining,
        "messages_depleted_at": acc.messages_depleted_at,
        "catalog_status": acc.catalog_status,
        "bundle_pack_code": acc.bundle_pack_code,
        "bundle_pack_name": acc.bundle_pack_name,
        "messages_total_granted": acc.messages_total_granted,
        "subscription_state": acc.subscription_state,
        "selected_products": acc.selected_products,
        "grace_started_at": acc.grace_started_at,
        "grace_days_remaining": grace_days,
        "delete_button_enabled": acc.delete_button_enabled,
        "created_at": acc.created_at,
        "updated_at": acc.updated_at,
    }


def assert_delete_allowed(db: Session, page_id: uuid.UUID) -> None:
    """Raise 403 unless the admin has switched the owner's delete button on.

    Deletes are hard and irreversible, so they stay locked by default: the
    owner phones the admin, the admin flips the flag on, the owner deletes,
    the admin flips it back off.
    """
    acc = get_for_page(db, page_id)
    if acc is None or not acc.delete_button_enabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Delete is disabled for this page. Contact admin to enable it.",
        )


def decrement_message(db: Session, page_id: uuid.UUID) -> Optional[models.PageAccount]:
    """One customer reply used: take one message off the page's balance."""
    return page_account_repo.decrement_message(db, page_id)


def refund_product_slot(db: Session, page_id: uuid.UUID, ref_id=None):
    """Give one product slot back (a product failed on our side)."""
    return page_account_repo.refund_product_slot(db, page_id, ref_id=ref_id)
