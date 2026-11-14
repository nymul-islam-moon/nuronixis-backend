"""Append-only entitlement ledger + subscription period access.

The ledger is the truth for balances; PageAccount holds cached projections
for the hot path. Nothing in here ever UPDATEs or DELETEs a ledger row —
corrections are made by appending an opposing row.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models
from app.constants import LedgerReason, PeriodStatus


# ── Periods ───────────────────────────────────────────────────────────────

def get_active_period(db: Session, page_id: uuid.UUID) -> Optional[models.SubscriptionPeriod]:
    return (db.query(models.SubscriptionPeriod)
            .filter(models.SubscriptionPeriod.page_id == page_id,
                    models.SubscriptionPeriod.status == PeriodStatus.ACTIVE)
            .order_by(models.SubscriptionPeriod.created_at.desc())
            .first())


def expiring_periods(db: Session, now: datetime, cutoff: datetime) -> list:
    """(period, page, account) rows of the active periods that end between now and cutoff, soonest first."""
    return (db.query(models.SubscriptionPeriod, models.Page, models.PageAccount)
            .join(models.Page, models.Page.id == models.SubscriptionPeriod.page_id)
            .outerjoin(models.PageAccount, models.PageAccount.page_id == models.SubscriptionPeriod.page_id)
            .filter(models.SubscriptionPeriod.status == PeriodStatus.ACTIVE,
                    models.SubscriptionPeriod.ends_at > now,
                    models.SubscriptionPeriod.ends_at <= cutoff)
            .order_by(models.SubscriptionPeriod.ends_at.asc())
            .all())


def list_periods(db: Session, page_id: uuid.UUID) -> List[models.SubscriptionPeriod]:
    """Newest first — the order the history view renders."""
    return (db.query(models.SubscriptionPeriod)
            .filter(models.SubscriptionPeriod.page_id == page_id)
            .order_by(models.SubscriptionPeriod.starts_at.desc())
            .all())


def expire_active_periods(db: Session, page_id: uuid.UUID) -> int:
    """Mark every still-active period for the page as expired. Called before
    a new period is opened so a page never has two active periods."""
    rows = (db.query(models.SubscriptionPeriod)
            .filter(models.SubscriptionPeriod.page_id == page_id,
                    models.SubscriptionPeriod.status == PeriodStatus.ACTIVE)
            .all())
    for row in rows:
        row.status = PeriodStatus.EXPIRED
    return len(rows)


def create_period(
    db: Session,
    page_id: uuid.UUID,
    pack_code: Optional[str],
    pack_name: Optional[str],
    pack_snapshot: Optional[dict],
    starts_at: datetime,
    ends_at: datetime,
    created_by_admin_id: Optional[uuid.UUID] = None,
) -> models.SubscriptionPeriod:
    period = models.SubscriptionPeriod(
        page_id=page_id,
        pack_code=pack_code,
        pack_name=pack_name,
        pack_snapshot_json=pack_snapshot,
        starts_at=starts_at,
        ends_at=ends_at,
        status=PeriodStatus.ACTIVE,
        created_by_admin_id=created_by_admin_id,
    )
    db.add(period)
    db.flush()
    return period


# ── Ledger ────────────────────────────────────────────────────────────────

def add_entry(
    db: Session,
    page_id: uuid.UUID,
    period_id: uuid.UUID,
    kind: str,
    delta: int,
    reason: str,
    ref_id: Optional[uuid.UUID] = None,
    note: Optional[str] = None,
    created_by_admin_id: Optional[uuid.UUID] = None,
) -> models.EntitlementLedger:
    """Append one row. Caller owns the commit so the ledger write can join the
    same transaction as the projection update it explains."""
    entry = models.EntitlementLedger(
        page_id=page_id,
        period_id=period_id,
        kind=kind,
        delta=delta,
        reason=reason,
        ref_id=ref_id,
        note=note,
        created_by_admin_id=created_by_admin_id,
    )
    db.add(entry)
    db.flush()
    return entry


def period_totals(db: Session, period_id: uuid.UUID) -> dict:
    """Per-period rollup the history view renders: granted / topped-up /
    used / refunded, split by kind."""
    rows = (db.query(models.EntitlementLedger.kind,
                     models.EntitlementLedger.reason,
                     func.coalesce(func.sum(models.EntitlementLedger.delta), 0))
            .filter(models.EntitlementLedger.period_id == period_id)
            .group_by(models.EntitlementLedger.kind,
                      models.EntitlementLedger.reason)
            .all())

    out = {
        "message": {"granted": 0, "topped_up": 0, "used": 0, "refunded": 0},
        "product_slot": {"granted": 0, "topped_up": 0, "used": 0, "refunded": 0},
    }
    for kind, reason, total in rows:
        total = int(total or 0)
        bucket = out.get(kind)
        if bucket is None:
            continue
        if reason == LedgerReason.INITIAL_GRANT:
            bucket["granted"] += total
        elif reason == LedgerReason.ADMIN_TOPUP:
            bucket["topped_up"] += total
        elif reason == LedgerReason.FAILED_PRODUCT_REFUND:
            bucket["refunded"] += total
        else:  # consume rows carry negative deltas
            bucket["used"] += abs(total)

    for bucket in out.values():
        bucket["provided"] = bucket["granted"] + bucket["topped_up"] + bucket["refunded"]
        bucket["remaining"] = bucket["provided"] - bucket["used"]
    return out


def list_topups(db: Session, period_id: uuid.UUID) -> List[models.EntitlementLedger]:
    """Top-up rows for one period, oldest first — rendered as their own lines
    nested under the plan in the history view."""
    return (db.query(models.EntitlementLedger)
            .filter(models.EntitlementLedger.period_id == period_id,
                    models.EntitlementLedger.reason == LedgerReason.ADMIN_TOPUP)
            .order_by(models.EntitlementLedger.created_at.asc())
            .all())
