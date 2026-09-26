"""Subscription-assignment orchestrator (S6.M10, Appendix F).

Admin-managed model: merchants never buy directly. Admin picks a BundlePack
and slider position for a page; this module applies the Appendix F.4 reset
atomically (server_paid_until / messages_remaining / product_slots_used /
subscription_state / grace_started_at) and creates a Purchase audit row.

Catalog products are NEVER touched by this reset — the merchant's uploaded
products persist across subscription changes.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.core import global_config
from app.modules.billing.repositories import (
    bundle_pack_repo,
    entitlement_ledger_repo,
    page_account_repo,
    purchase_repo,
)
from app.modules.billing.services import bundle_pack_service
from app.modules.billing.services import server_capacity_service
from app.modules.pages.services import page_service
from app.constants import SubscriptionState, CatalogStatus, LedgerKind, LedgerReason
from app.schemas_admin import SubscriptionAssignRequest


def _get_pack_or_400(db: Session, code: str) -> models.BundlePack:
    pack = bundle_pack_repo.get_by_code(db, code)
    if not pack:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Bundle pack '{code}' not found",
        )
    if not pack.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Bundle pack '{code}' is not active",
        )
    return pack


def assign_to_page(
    db: Session,
    page_id: uuid.UUID,
    data: SubscriptionAssignRequest,
    by_admin_id: Optional[uuid.UUID] = None,
) -> dict:
    """Admin assigns / re-assigns a BundlePack to a page (Appendix F.4).

    Full replace — no rollover, no proration. Catalog preserved.
    Returns dict: page_account, purchase, grant summary.
    """
    page = page_service.get_page_or_404(db, page_id)

    pack = _get_pack_or_400(db, data.bundle_pack_code)
    grant = bundle_pack_service.compute_grant(pack, data.selected_products)

    # Phase 3 (server/subscription capacity link) — hard gate. Assigning a
    # plan whose product slots would exceed the server's remaining capacity
    # is refused with a clear message, not silently allowed (matches the
    # live capacity status already shown on every plan in the admin list).
    server_capacity_service.assert_capacity_for_assignment(
        db, page_id, grant["upload_slots_granted"]
    )

    # Worker-allocation redesign — sell-side gate, independent of the
    # storage gate above. A page could pass storage but fail here (this
    # plan tier's worker-slot ceiling is full) or vice versa; each is its
    # own real block with its own message. This is a capacity-PLANNING
    # check only — it never touches live worker dispatch (see
    # server_capacity_service module notes on slots_for_plan).
    server_capacity_service.assert_worker_slot_for_assignment(
        db, page_id, pack.code, pack.worker_weight
    )

    # Global sell-side gate — the per-tier check above only looks at THIS
    # plan in isolation; this catches the case where several different
    # tiers' combined worst-case worker demand exceeds the server's total,
    # even though each tier alone looked fine.
    server_capacity_service.assert_total_worker_demand(
        db, page_id, pack.worker_weight
    )

    acc = page_account_repo.get_or_create(db, page_id)

    now = datetime.utcnow()
    acc.bundle_pack_code = pack.code
    acc.bundle_pack_name = pack.name
    acc.selected_products = data.selected_products
    acc.server_paid_until = now + timedelta(days=grant["duration_days_granted"])
    acc.messages_remaining = grant["messages_granted"]
    acc.messages_total_granted = grant["messages_granted"]
    acc.messages_depleted_at = None
    acc.product_slots_purchased = grant["upload_slots_granted"]
    acc.product_slots_used = 0
    acc.subscription_state = SubscriptionState.ACTIVE
    acc.grace_started_at = None
    acc.catalog_status = CatalogStatus.ACTIVE if grant["upload_slots_granted"] > 0 else CatalogStatus.NEW

    # Assigning a subscription is an explicit "make this page live" signal —
    # flip llm_enabled on. Meta not being connected yet is harmless: the
    # runtime gate blocks separately on is_meta_connected, and once Meta
    # comes online, the bot starts responding without any extra admin
    # click. Exception: if the admin explicitly turned Nuronixis off via the
    # manual toggle (llm_manually_disabled), that decision sticks — a plan
    # assignment/renewal is not an implicit "turn it back on" and must not
    # silently undo the admin's own choice.
    if not page.llm_enabled and not page.llm_manually_disabled:
        page.llm_enabled = True

    # Drop the cached gate snapshot — expiry, state, and message balance
    # all just changed. Next inbound message will refill from Postgres.
    from app.integrations import subscription_cache
    subscription_cache.invalidate(page_id)

    # Close any period still open and start a fresh one. No rollover: whatever
    # the previous period had left is forfeited at expiry by design (v4 policy
    # — the owner buys a new plan outright rather than upgrading).
    entitlement_ledger_repo.expire_active_periods(db, page_id)
    period = entitlement_ledger_repo.create_period(
        db,
        page_id=page_id,
        pack_code=pack.code,
        pack_name=pack.name,
        pack_snapshot={
            "code": pack.code,
            "name": pack.name,
            "price_bdt": pack.price_bdt,
            "duration_days": grant["duration_days_granted"],
            "messages": grant["messages_granted"],
            "upload_slots": grant["upload_slots_granted"],
            "selected_products": data.selected_products,
        },
        starts_at=now,
        ends_at=acc.server_paid_until,
        created_by_admin_id=by_admin_id,
    )
    if grant["messages_granted"]:
        entitlement_ledger_repo.add_entry(
            db, page_id, period.id, LedgerKind.MESSAGE,
            grant["messages_granted"], LedgerReason.INITIAL_GRANT,
            created_by_admin_id=by_admin_id,
        )
    if grant["upload_slots_granted"]:
        entitlement_ledger_repo.add_entry(
            db, page_id, period.id, LedgerKind.PRODUCT_SLOT,
            grant["upload_slots_granted"], LedgerReason.INITIAL_GRANT,
            created_by_admin_id=by_admin_id,
        )

    amount_bdt = data.amount_paid_bdt if data.amount_paid_bdt is not None else pack.price_bdt
    purchase = models.Purchase(
        page_id=page_id,
        sku_type="bundle_pack",
        sku_ref_id=pack.id,
        amount_paid_cents=amount_bdt * 100,      # store as cents for legacy invoice code
        payment_method=data.payment_method,
        payment_ref=data.payment_ref,
        payment_note=data.payment_note,
        granted_product_slots=grant["upload_slots_granted"],
        granted_messages=grant["messages_granted"],
        granted_server_days=grant["duration_days_granted"],
    )
    purchase = purchase_repo.create(db, purchase)
    db.commit()
    db.refresh(acc)

    return {
        "page_account": acc,
        "purchase": purchase,
        "grant": grant,
        "period": period,
    }


def get_subscription_summary(db: Session, page_id: uuid.UUID) -> dict:
    """Return the page's current subscription snapshot enriched with
    BundlePack code + name + grace-days-remaining."""
    page_service.get_page_or_404(db, page_id)
    acc = page_account_repo.get_or_create(db, page_id)
    grace_days = None
    if acc.subscription_state == SubscriptionState.GRACE and acc.grace_started_at:
        window = global_config.grace_period_days(db)
        elapsed = (datetime.utcnow() - acc.grace_started_at).days
        grace_days = max(0, window - elapsed)
    return {
        "account": acc,
        "grace_days_remaining": grace_days,
    }
