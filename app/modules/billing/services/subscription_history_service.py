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
from app.modules.catalog.repositories import product_repo


def _serialize_topup(row) -> dict:
    return {
        "id": str(row.id),
        "kind": row.kind,
        "amount": row.delta,
        "note": row.note,
        "created_at": row.created_at.isoformat(),
    }


def _serialize_period(db: Session, period, now: datetime, page_id: uuid.UUID, is_current: bool) -> dict:
    totals = entitlement_ledger_repo.period_totals(db, period.id)
    topups = [_serialize_topup(r) for r in entitlement_ledger_repo.list_topups(db, period.id)]

    is_expired = period.status == PeriodStatus.EXPIRED or period.ends_at <= now
    days_remaining = None
    if not is_expired:
        days_remaining = max(0, (period.ends_at - now).days)

    msg = totals[LedgerKind.MESSAGE]
    slot = totals[LedgerKind.PRODUCT_SLOT]

    out = {
        "id": str(period.id),
        "pack_code": period.pack_code,
        "pack_name": period.pack_name,
        "starts_at": period.starts_at.isoformat(),
        "ends_at": period.ends_at.isoformat(),
        "status": PeriodStatus.EXPIRED if is_expired else PeriodStatus.ACTIVE,
        "days_remaining": days_remaining,
        "created_at": period.created_at.isoformat(),

        # Nested top-up lines, oldest first.
        "topups": topups,

        # Per-kind rollup. This is entitlement-ledger ARITHMETIC (slots
        # granted/used/remaining), not a live read of the products table —
        # see product_status below for the real catalog state.
        "messages": msg,
        "product_slots": slot,
        "forfeited": is_expired,
    }

    # Real product-table breakdown — only meaningful for the CURRENT period,
    # since products belong to the page (not to a specific historical
    # period) and an expired period's "used" count is frozen ledger math
    # that no longer corresponds to what's actually on the page today.
    # This can legitimately differ from product_slots.used (e.g. a product
    # stuck in "processing", or one that failed enrichment and was never
    # counted live) — that gap is exactly what was missing before.
    if is_current:
        out["product_status"] = product_repo.product_status_breakdown(db, page_id)

    return out


def get_history(db: Session, page_id: uuid.UUID) -> dict:
    """Full period-grouped history for one page, newest period first."""
    now = datetime.utcnow()
    periods = entitlement_ledger_repo.list_periods(db, page_id)
    return {
        "page_id": str(page_id),
        "periods": [
            _serialize_period(db, p, now, page_id, is_current=(i == 0))
            for i, p in enumerate(periods)
        ],
    }


def list_expiring_soon(db: Session, days: int = 7) -> List[dict]:
    """Active periods ending within `days`. The admin's call list — these are
    the owners to phone about buying the next plan."""
    from datetime import timedelta

    from app import models

    now = datetime.utcnow()
    cutoff = now + timedelta(days=days)
    rows = (db.query(models.SubscriptionPeriod, models.Page, models.PageAccount)
            .join(models.Page, models.Page.id == models.SubscriptionPeriod.page_id)
            .outerjoin(models.PageAccount,
                       models.PageAccount.page_id == models.SubscriptionPeriod.page_id)
            .filter(models.SubscriptionPeriod.status == PeriodStatus.ACTIVE,
                    models.SubscriptionPeriod.ends_at > now,
                    models.SubscriptionPeriod.ends_at <= cutoff)
            .order_by(models.SubscriptionPeriod.ends_at.asc())
            .all())

    out = []
    for period, page, acc in rows:
        out.append({
            "page_id": str(page.id),
            "page_name": page.page_name,
            "pack_code": period.pack_code,
            "pack_name": period.pack_name,
            "ends_at": period.ends_at.isoformat(),
            "days_remaining": max(0, (period.ends_at - now).days),
            "messages_remaining": acc.messages_remaining if acc else None,
            "subscription_state": acc.subscription_state if acc else None,
        })
    return out


EXPIRY_WARNING_DAYS = 5
LOW_MESSAGE_RATIO = 0.10


def get_alerts(db: Session, page_id: uuid.UUID) -> dict:
    """Owner-dashboard banners. Pure read — no cron, no notifications.

    Three cases, most severe first:
      paused   — bot is silent right now (expired, or messages at zero)
      expiring — plan ends within EXPIRY_WARNING_DAYS
      low_messages — balance under LOW_MESSAGE_RATIO of what the period provided
    """
    from app.modules.billing.repositories import page_account_repo

    now = datetime.utcnow()
    acc = page_account_repo.get_by_page_id(db, page_id)
    period = entitlement_ledger_repo.get_active_period(db, page_id)

    alerts: List[dict] = []
    if acc is None:
        return {"page_id": str(page_id), "alerts": alerts}

    expired = period is None or period.ends_at <= now
    out_of_messages = acc.messages_remaining <= 0

    if expired:
        alerts.append({
            "level": "paused",
            "code": "subscription_expired",
            "message": "Bot replies are paused — your plan has ended. Contact admin to buy a new plan.",
        })
    elif out_of_messages:
        alerts.append({
            "level": "paused",
            "code": "messages_exhausted",
            "message": "Bot replies are paused — you are out of messages. Contact admin to top up.",
        })

    if period is not None and not expired:
        days_left = max(0, (period.ends_at - now).days)
        if days_left <= EXPIRY_WARNING_DAYS:
            alerts.append({
                "level": "warning",
                "code": "expiring_soon",
                "days_remaining": days_left,
                "message": f"Subscription expires in {days_left} day(s) — contact admin to renew.",
            })

        if not out_of_messages:
            provided = entitlement_ledger_repo.period_totals(db, period.id)[LedgerKind.MESSAGE]["provided"]
            if provided > 0 and acc.messages_remaining <= provided * LOW_MESSAGE_RATIO:
                alerts.append({
                    "level": "warning",
                    "code": "messages_low",
                    "messages_remaining": acc.messages_remaining,
                    "message": f"Messages running low ({acc.messages_remaining} left) — contact admin to top up.",
                })

    return {
        "page_id": str(page_id),
        "messages_remaining": acc.messages_remaining,
        "ends_at": period.ends_at.isoformat() if period else None,
        "alerts": alerts,
    }
