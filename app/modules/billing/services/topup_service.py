"""Mid-period top-up (v4 policy).

The owner's plan runs for a fixed window. If the message balance runs out
before that window closes, the owner phones the admin and buys more
messages *on the same plan* — the admin applies it here.

The one rule that makes this different from assigning a plan: a top-up buys
QUANTITY, never TIME. `server_paid_until` / `period.ends_at` are never moved.
Day 30 arrives on schedule no matter how many top-ups happened, and whatever
is left over on that day is forfeited.

Messages ONLY — product slots are never top-uppable (subscription/server
capacity redesign, worker-allocation phase). A page's product footprint is
fixed for the whole cycle the moment it's assigned: the storage-capacity gate
AND the new worker-slot-per-plan-tier gate both depend on a plan's product
count being a stable, known number — if top-up could grow it mid-cycle, both
of those gates would need re-checking against a moving target on every
top-up, and "which fixed tier is this page really sized like" would stop
being a knowable answer. A page that under-used its product allocation
already gets the difference as bonus messages at assignment time
(BundlePack.msg_per_skipped_product / bundle_pack_service._auto_ratio) — if
an owner wants more product slots than that, the only path is a new
subscription assignment, which is the intended upgrade lever.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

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
from app.modules.pages.services import page_service


def apply_topup(
    db: Session,
    page_id: uuid.UUID,
    messages: int = 0,
    note: Optional[str] = None,
    by_admin_id: Optional[uuid.UUID] = None,
) -> dict:
    """Add messages to the page's CURRENT period. Messages only — see
    module docstring for why product slots are never top-uppable.

    Rejects when there is no active period — an expired plan can't be topped
    up, the owner has to buy a new plan (policy: no upgrades, buy again).
    """
    page = page_service.get_page_or_404(db, page_id)

    if messages < 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Top-up amount cannot be negative",
        )
    if messages == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Top-up must add a positive number of messages",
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

    # ── Ledger (truth) ────────────────────────────────────────────────────
    entitlement_ledger_repo.add_entry(
        db, page_id, period.id, LedgerKind.MESSAGE, messages,
        LedgerReason.ADMIN_TOPUP, note=note, created_by_admin_id=by_admin_id,
    )

    # ── Projection (hot path) ─────────────────────────────────────────────
    # NOTE: server_paid_until is deliberately untouched. A top-up buys
    # quantity, not time.
    acc.messages_remaining += messages
    acc.messages_total_granted = (acc.messages_total_granted or 0) + messages
    acc.messages_depleted_at = None

    # Revive a page that was halted purely because messages ran dry. A page in
    # GRACE has expired server time, which a top-up does not buy back — it
    # stays gated until a new plan is assigned.
    revived = False
    if acc.subscription_state == SubscriptionState.HALTED and acc.messages_remaining > 0:
        acc.subscription_state = SubscriptionState.ACTIVE
        revived = True
    if acc.catalog_status == CatalogStatus.MESSAGES_DEPLETED and acc.messages_remaining > 0:
        acc.catalog_status = CatalogStatus.ACTIVE

    if revived and not page.llm_enabled:
        # llm_enabled mirrors subscription state end to end; bringing the
        # subscription back to ACTIVE turns the bot back on. Exception:
        # admin's manual off-switch sticks — see subscription_service's
        # assign_to_page for the matching guard and full rationale.
        page.llm_enabled = True

    db.commit()
    db.refresh(acc)

    from app.integrations import subscription_cache
    subscription_cache.invalidate(page_id)
    from app.modules.billing.services import subscription_notices   # noqa: PLC0415
    subscription_notices.after_renewal(db, page_id)
    if messages:
        subscription_notices.tell_owner_plan(db, page_id, messages_added=messages)

    return {
        "page_account": acc,
        "period": period,
        "messages_added": messages,
        "revived": revived,
    }
