"""Mid-period top-up (v4 policy).

The owner's plan runs for a fixed window. If the message balance runs out
before that window closes, the owner phones the admin and buys more messages
(or upload slots) *on the same plan* — the admin applies it here.

The one rule that makes this different from assigning a plan: a top-up buys
QUANTITY, never TIME. `server_paid_until` / `period.ends_at` are never moved.
Day 30 arrives on schedule no matter how many top-ups happened, and whatever
is left over on that day is forfeited.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.constants import (
    CatalogStatus,
    LedgerKind,
    LedgerReason,
    SubscriptionState,
)
from app.modules.billing.repositories import (
    entitlement_ledger_repo,
    page_account_repo,
)
from app.modules.billing.services import server_capacity_service
from app.modules.pages.services import page_service


def apply_topup(
    db: Session,
    page_id: uuid.UUID,
    messages: int = 0,
    product_slots: int = 0,
    note: Optional[str] = None,
    by_admin_id: Optional[uuid.UUID] = None,
) -> dict:
    """Add messages and/or upload slots to the page's CURRENT period.

    Rejects when there is no active period — an expired plan can't be topped
    up, the owner has to buy a new plan (policy: no upgrades, buy again).
    """
    page = page_service.get_page_or_404(db, page_id)

    if messages < 0 or product_slots < 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Top-up amounts cannot be negative",
        )
    if messages == 0 and product_slots == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Top-up must add messages or product slots",
        )

    acc = page_account_repo.get_by_page_id(db, page_id)
    if acc is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Page has no subscription — assign a plan first",
        )

    period = entitlement_ledger_repo.get_active_period(db, page_id)
    if period is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No active subscription period — assign a new plan instead",
        )

    now = datetime.utcnow()
    if period.ends_at <= now:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Subscription period has ended — assign a new plan instead",
        )

    # Same server-capacity gate as assigning a plan — a top-up adds real
    # product rows too, so it must not be able to push the page (and the
    # server) past what the disk can actually hold.
    server_capacity_service.assert_capacity_for_topup(db, page_id, product_slots)

    # ── Ledger (truth) ────────────────────────────────────────────────────
    if messages:
        entitlement_ledger_repo.add_entry(
            db, page_id, period.id, LedgerKind.MESSAGE, messages,
            LedgerReason.ADMIN_TOPUP, note=note, created_by_admin_id=by_admin_id,
        )
    if product_slots:
        entitlement_ledger_repo.add_entry(
            db, page_id, period.id, LedgerKind.PRODUCT_SLOT, product_slots,
            LedgerReason.ADMIN_TOPUP, note=note, created_by_admin_id=by_admin_id,
        )

    # ── Projection (hot path) ─────────────────────────────────────────────
    # NOTE: server_paid_until is deliberately untouched. A top-up buys
    # quantity, not time.
    if messages:
        acc.messages_remaining += messages
        acc.messages_total_granted = (acc.messages_total_granted or 0) + messages
        acc.messages_depleted_at = None
    if product_slots:
        acc.product_slots_purchased += product_slots

    # Revive a page that was halted purely because messages ran dry. A page in
    # GRACE has expired server time, which a top-up does not buy back — it
    # stays gated until a new plan is assigned.
    revived = False
    if acc.subscription_state == SubscriptionState.HALTED and acc.messages_remaining > 0:
        acc.subscription_state = SubscriptionState.ACTIVE
        revived = True
    if acc.catalog_status == CatalogStatus.MESSAGES_DEPLETED and acc.messages_remaining > 0:
        acc.catalog_status = CatalogStatus.ACTIVE

    if revived and not page.llm_enabled and not page.llm_manually_disabled:
        # llm_enabled mirrors subscription state end to end; bringing the
        # subscription back to ACTIVE turns the bot back on. Exception:
        # admin's manual off-switch sticks — see subscription_service's
        # assign_to_page for the matching guard and full rationale.
        page.llm_enabled = True

    db.commit()
    db.refresh(acc)

    from app.integrations import subscription_cache
    subscription_cache.invalidate(page_id)

    return {
        "page_account": acc,
        "period": period,
        "messages_added": messages,
        "product_slots_added": product_slots,
        "revived": revived,
    }
