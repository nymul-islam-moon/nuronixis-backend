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


def _live_product_count(db: Session, page_id: uuid.UUID) -> int:
    """Live-product tally straight from the products table (via catalog's
    service to keep cross-module reads through the service boundary). Used
    as the authoritative slots-used value so pre-fix drift (e.g. a page that
    accumulated 40 products before the counter was wired) can't leak past
    the cap. `PageAccount.product_slots_used` is kept in sync as a cheap
    read cache but the count is the source of truth for gate decisions."""
    from app.modules.catalog.services import product_service
    return product_service.count_products_for_page(db, page_id)


def product_slots_available(db: Session, page_id: uuid.UUID, delta: int = 1) -> tuple[bool, int, int]:
    """S6 product-slot cap check for the catalog upload/enrichment gates.

    Returns (ok, remaining, purchased). `ok` is True if the page can consume
    `delta` more slots without exceeding its BundlePack allocation. Uses the
    live products count (authoritative) rather than the cached counter, so
    pages with pre-fix drift are gated correctly on first check.
    """
    acc = page_account_repo.get_by_page_id(db, page_id)
    if acc is None:
        return (False, 0, 0)
    used = _live_product_count(db, page_id)
    remaining = max(0, acc.product_slots_purchased - used)
    return (remaining >= delta, remaining, acc.product_slots_purchased)


def consume_product_slot(db: Session, page_id: uuid.UUID) -> Optional[models.PageAccount]:
    """S6 product-slot cap enforcement — atomic slot consume on new-Product
    creation. Re-checks the live-product count against the purchase cap
    inside the same transaction so a concurrent enrichment can't slip past.
    Returns the updated PageAccount on success, None if the cap was reached
    (caller must abort the Product insert)."""
    acc = page_account_repo.get_by_page_id(db, page_id)
    if acc is None:
        return None
    used_now = _live_product_count(db, page_id)
    if used_now >= acc.product_slots_purchased:
        return None
    # Keep the cached counter in sync with the (soon-to-be) live count.
    acc.product_slots_used = used_now + 1
    page_account_repo.save(db, acc)
    return acc


def release_product_slot(db: Session, page_id: uuid.UUID, count: int = 1) -> None:
    """S6 slot-cap accounting — sync the cached `product_slots_used` counter
    to the live-product count after a delete. Silent no-op if the page has
    no account row."""
    if count <= 0:
        return
    acc = page_account_repo.get_by_page_id(db, page_id)
    if acc is None:
        return
    acc.product_slots_used = _live_product_count(db, page_id)
    page_account_repo.save(db, acc)


def as_out_dict(acc: models.PageAccount, db: Optional[Session] = None) -> dict:
    """Enrich the ORM row with computed product_slots_remaining and, when a
    Session is passed, subscription-summary fields (BundlePack code / name
    and remaining grace days). `product_slots_used` is taken from the live
    products count when a Session is available — the cached counter is only
    a fallback for callers that skip the DB lookup."""
    from app.core import global_config           # local import → avoids cycle at module load
    used = acc.product_slots_used
    if db is not None:
        used = _live_product_count(db, acc.page_id)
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
