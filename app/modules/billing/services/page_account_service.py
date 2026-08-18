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


def get_for_page(db: Session, page_id: uuid.UUID) -> Optional[models.PageAccount]:
    """Fast lookup for other modules (rule-2 boundary). Returns None if
    the page has no PageAccount row yet (pre-M10 state)."""
    return page_account_repo.get_by_page_id(db, page_id)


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


def sweep_server_statuses(db: Session) -> dict:
    """Recompute server_status for every PageAccount and commit transitions.

    Runs from the daily billing scheduler (S6.M1) and from the admin manual-
    trigger endpoint. Returns a summary of transitions for logging / test
    assertions:

        {
            "scanned": int,
            "transitions": {"active->grace": N, "grace->lapsed": N, ...},
            "final_counts": {"active": N, "grace": N, "lapsed": N},
        }
    """
    accounts = page_account_repo.list_all(db)
    transitions: dict[str, int] = {}
    final_counts = {"active": 0, "grace": 0, "lapsed": 0}
    changed = False
    for acc in accounts:
        before = acc.server_status
        refresh_status(acc)
        after = acc.server_status
        if before != after:
            key = f"{before}->{after}"
            transitions[key] = transitions.get(key, 0) + 1
            changed = True
        final_counts[after] = final_counts.get(after, 0) + 1
    if changed:
        db.commit()
    return {
        "scanned": len(accounts),
        "transitions": transitions,
        "final_counts": final_counts,
    }


def as_out_dict(acc: models.PageAccount, db: Optional[Session] = None) -> dict:
    """Enrich the ORM row with computed product_slots_remaining and, when a
    Session is passed, subscription-summary fields (BundlePack code / name
    and remaining grace days). `db` is optional so pre-M10 call sites keep
    working — those get subscription fields as None."""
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
        "server_tier_id": acc.server_tier_id,
        "server_paid_until": acc.server_paid_until,
        "server_status": acc.server_status,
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
