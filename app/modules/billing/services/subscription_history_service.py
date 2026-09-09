"""Subscription history — one payload, two panels.

The admin panel renders this for any page (picked from a dropdown); the page
owner's panel renders exactly the same structure for their own page only. The
shape is identical so the frontend ships one component.

History is grouped BY PERIOD, not chronologically flat: each plan the page
bought is one block, and the top-ups applied during that plan are nested
underneath it — so "what the plan gave" reads separately from "what was added
on top" and "what was actually used".
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import List, Optional

from sqlalchemy.orm import Session

from app.constants import LedgerKind, PeriodStatus
from app.modules.billing.repositories import entitlement_ledger_repo


def _serialize_topup(row) -> dict:
    return {
        "id": str(row.id),
        "kind": row.kind,
        "amount": row.delta,
        "note": row.note,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "created_by_admin_id": str(row.created_by_admin_id) if row.created_by_admin_id else None,
    }


def _serialize_period(db: Session, period, now: datetime) -> dict:
    totals = entitlement_ledger_repo.period_totals(db, period.id)
    topups = [_serialize_topup(r) for r in entitlement_ledger_repo.list_topups(db, period.id)]

    is_expired = period.status == PeriodStatus.EXPIRED or period.ends_at <= now
    days_remaining = None
    if not is_expired:
        days_remaining = max(0, (period.ends_at - now).days)

    msg = totals[LedgerKind.MESSAGE]
    slot = totals[LedgerKind.PRODUCT_SLOT]

    return {
        "id": str(period.id),
        "pack_code": period.pack_code,
        "pack_name": period.pack_name,
        "pack_snapshot": period.pack_snapshot_json,
        "starts_at": period.starts_at.isoformat() if period.starts_at else None,
        "ends_at": period.ends_at.isoformat() if period.ends_at else None,
        "status": PeriodStatus.EXPIRED if is_expired else PeriodStatus.ACTIVE,
        "days_remaining": days_remaining,
        "created_at": period.created_at.isoformat() if period.created_at else None,

        # Nested top-up lines, oldest first.
        "topups": topups,

        # Per-kind rollup. For an expired period `remaining` is what was
        # forfeited at expiry — the UI labels it that way.
        "messages": msg,
        "product_slots": slot,
        "forfeited": is_expired,
    }


def get_history(db: Session, page_id: uuid.UUID) -> dict:
    """Full period-grouped history for one page, newest period first."""
    now = datetime.utcnow()
    periods = entitlement_ledger_repo.list_periods(db, page_id)
    return {
        "page_id": str(page_id),
        "periods": [_serialize_period(db, p, now) for p in periods],
    }
