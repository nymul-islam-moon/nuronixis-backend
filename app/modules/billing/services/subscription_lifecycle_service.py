"""Subscription-state machine sweep (S6.M11 / M14 / M15).

Runs from the billing scheduler + admin manual trigger. One pass evaluates
every PageAccount and applies these transitions per Appendix F.3:

    ACTIVE   + server_paid_until < now   → GRACE (edge: no msg burn but
                                            30d elapsed)
    HALTED   + server_paid_until < now   → GRACE (banner switches amber→red)
    GRACE    + grace_started_at + N days → hard-delete (N =
                                            global_config.grace_period_days)

The ACTIVE→HALTED (msg=0) transition is event-driven and lives in
page_account_repo.decrement_message — this sweep only picks up time-driven
transitions.

Returns a summary dict, printed to stdout by the scheduler that calls this.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.constants import SubscriptionState
from app.core import global_config
from app.modules.billing.repositories import (
    hard_delete_repo,
    page_account_repo,
)


logger = logging.getLogger(__name__)


def _bump(counts: dict[str, int], key: str) -> None:
    counts[key] = counts.get(key, 0) + 1


def sweep_lifecycle(db: Session) -> dict:
    """Drive the 3-state machine + hard-delete pass. Commits its own writes.

    Skips accounts in subscription_state='inactive' (never assigned a
    BundlePack — those pre-M10 rows have no server_paid_until anyway).
    """
    now = datetime.utcnow()
    grace_window = timedelta(days=global_config.grace_period_days(db))

    accounts = page_account_repo.list_all(db)
    transitions: dict[str, int] = {}
    deleted_pages: list[str] = []
    total_wipe_counts: dict[str, int] = {}

    for acc in accounts:
        state = acc.subscription_state
        if state in (SubscriptionState.INACTIVE,):
            continue

        # ACTIVE / HALTED → GRACE when server_paid_until falls behind now.
        # Runtime gate handles this inline for pages that receive messages;
        # this branch is the safety net for pages that go completely quiet.
        if state in (SubscriptionState.ACTIVE, SubscriptionState.HALTED) and acc.server_paid_until and acc.server_paid_until < now:
            before = state
            acc.subscription_state = SubscriptionState.GRACE
            acc.grace_started_at = now
            # Keep Page.llm_enabled in lockstep with subscription state.
            from app.modules.pages.services import page_service  # noqa: PLC0415
            page = page_service.get_page(db, acc.page_id)
            if page is not None and page.llm_enabled:
                page.llm_enabled = False
            # Close the subscription period too — its leftovers are forfeited.
            from app.modules.billing.repositories import entitlement_ledger_repo
            entitlement_ledger_repo.expire_active_periods(db, acc.page_id)
            _bump(transitions, f"{before}->grace")
            db.commit()
            from app.integrations import subscription_cache
            subscription_cache.invalidate(acc.page_id)
            continue

        # GRACE → hard delete
        if state == SubscriptionState.GRACE and acc.grace_started_at and (now - acc.grace_started_at) >= grace_window:
            page_id = acc.page_id
            grace_started = acc.grace_started_at
            wipe = hard_delete_repo.wipe_for_page(db, page_id)
            # What has no foreign key: webhook events, conversation log files, caches.
            from app.modules.pages.services import page_cleanup, page_service  # noqa: PLC0415
            page = page_service.get_page(db, page_id)
            if page is not None:
                wipe.update({k: v for k, v in page_cleanup.purge_page_traces(
                    db, page_id=page_id, meta_page_id=page.meta_page_id,
                    page_username=page.page_username).items() if isinstance(v, int)})
            # N9 — audit trail for an irreversible delete.
            logger.warning(
                "[AUDIT] hard-deleted page data page_id=%s grace_started_at=%s "
                "grace_window_days=%s counts=%s",
                page_id, grace_started.isoformat(), grace_window.days, wipe,
            )
            _bump(transitions, "grace->deleted")
            deleted_pages.append(str(page_id))
            for k, v in wipe.items():
                total_wipe_counts[k] = total_wipe_counts.get(k, 0) + v
            from app.integrations import subscription_cache
            subscription_cache.invalidate(page_id)

    _send_notices(db, accounts, set(deleted_pages))

    return {
        "scanned": len(accounts),
        "transitions": transitions,
        "deleted_pages": deleted_pages,
        "wipe_counts": total_wipe_counts,
        "grace_window_days": grace_window.days,
    }


def _send_notices(db: Session, accounts, deleted: set[str]) -> None:
    """After the transitions: plan ending / ended / messages low notices for every Page that still exists."""
    from app.modules.billing.services import subscription_notices   # noqa: PLC0415
    from app.modules.pages.services import page_service              # noqa: PLC0415
    for acc in accounts:
        if str(acc.page_id) in deleted or acc.subscription_state == SubscriptionState.INACTIVE:
            continue
        try:
            page = page_service.get_page(db, acc.page_id)
            if page is not None:
                subscription_notices.check(db, acc, page)
        except Exception as exc:  # noqa: BLE001 — a notice never stops the sweep
            db.rollback()
            logger.warning("[LIFECYCLE] notice for page %s failed: %s", acc.page_id, type(exc).__name__)


def wipe_page_data(db: Session, page_id) -> dict[str, int]:
    """Delete a page's per-page rows (orders and items, order groups, saved checkout
    info, stock requests, uploads, products, sessions, account, cost summary), children
    before parents. Used by a page delete so no order still points at a product when the
    page row goes. Commits; returns per-table counts."""
    return hard_delete_repo.wipe_for_page(db, page_id)


def list_pending_wipe(db: Session) -> list[dict]:
    """N9 — pages in GRACE with the date their data will be deleted, soonest
    first, so the admin can warn the owner before the sweep runs."""
    now = datetime.utcnow()
    grace_window = timedelta(days=global_config.grace_period_days(db))
    rows = []
    for acc in page_account_repo.list_all(db):
        if acc.subscription_state != SubscriptionState.GRACE or not acc.grace_started_at:
            continue
        wipe_at = acc.grace_started_at + grace_window
        rows.append({
            "page_id": str(acc.page_id),
            "grace_started_at": acc.grace_started_at.isoformat(),
            "wipe_at": wipe_at.isoformat(),
            "days_left": max(0, (wipe_at - now).days),
            "overdue": wipe_at <= now,
        })
    rows.sort(key=lambda r: r["wipe_at"])
    return rows


def next_due(db: Session) -> datetime | None:
    """When the next time-driven change is due: a paid period ends (→ grace) or a grace period runs out (→ delete)."""
    times = []
    period_end = page_account_repo.next_period_end(db)
    if period_end is not None:
        times.append(period_end)
    grace_start = page_account_repo.oldest_grace_start(db)
    if grace_start is not None:
        times.append(grace_start + timedelta(days=global_config.grace_period_days(db)))
    return min(times) if times else None
