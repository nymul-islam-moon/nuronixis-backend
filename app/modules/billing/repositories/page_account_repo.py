import uuid
from typing import List, Optional
from sqlalchemy.orm import Session
from app import models
from app.constants import SubscriptionState, CatalogStatus, LedgerKind, LedgerReason
from app.core.list_query import ListParams, paginate, search, sorted_by

SUBSCRIPTION_STATES = ("active", "halted", "grace", "inactive")
SUBSCRIPTION_SORTS = {
    "page_name": models.Page.page_name,
    "created_at": models.Page.created_at,
    "messages_remaining": models.PageAccount.messages_remaining,
    "server_paid_until": models.PageAccount.server_paid_until,
}


def _state_expr():
    from sqlalchemy import String, cast, func  # noqa: PLC0415
    return func.coalesce(cast(models.PageAccount.subscription_state, String), "inactive")


def list_subscription_page(db: Session, params: ListParams, state: Optional[str] = None):
    """(one page of (Page, PageAccount | None), total): every Page, with its account when it has one.
    `state` keeps one subscription state (a Page with no account counts as inactive); search matches the
    Page name and username; sort page_name, created_at, messages_remaining, server_paid_until."""
    q = (db.query(models.Page, models.PageAccount)
         .outerjoin(models.PageAccount, models.PageAccount.page_id == models.Page.id))
    if state in SUBSCRIPTION_STATES:
        q = q.filter(_state_expr() == state)
    q = search(q, params.q, models.Page.page_name, models.Page.page_username)
    q = sorted_by(q, params, SUBSCRIPTION_SORTS, default="created_at", tiebreak=models.Page.id)
    return paginate(q, params)


def state_counts(db: Session) -> dict:
    """{state: number of Pages, "all": total} over every Page, in one grouped query."""
    from sqlalchemy import func  # noqa: PLC0415
    expr = _state_expr()
    rows = (db.query(expr, func.count(models.Page.id))
            .select_from(models.Page)
            .outerjoin(models.PageAccount, models.PageAccount.page_id == models.Page.id)
            .group_by(expr).all())
    counts = {k: 0 for k in SUBSCRIPTION_STATES}
    for key, n in rows:
        counts[str(key)] = n
    counts["all"] = sum(counts.values())
    return counts


def get_by_page_id(db: Session, page_id: uuid.UUID) -> Optional[models.PageAccount]:
    return (db.query(models.PageAccount)
            .filter(models.PageAccount.page_id == page_id).first())


def get_by_page_ids(db: Session, page_ids: list) -> dict:
    """{page id: PageAccount} for these pages, one query."""
    if not page_ids:
        return {}
    rows = db.query(models.PageAccount).filter(models.PageAccount.page_id.in_(page_ids)).all()
    return {r.page_id: r for r in rows}


def list_all(db: Session) -> List[models.PageAccount]:
    """Every PageAccount row. Used by the daily server-status sweep (S6.M1)."""
    return db.query(models.PageAccount).all()


def get_or_create(db: Session, page_id: uuid.UUID) -> models.PageAccount:
    row = get_by_page_id(db, page_id)
    if row:
        return row
    row = models.PageAccount(page_id=page_id)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def save(db: Session, acc: models.PageAccount) -> models.PageAccount:
    db.commit()
    db.refresh(acc)
    return acc


def increment_product_slots_used(db: Session, page_id: uuid.UUID,
                                 ref_id: Optional[uuid.UUID] = None) -> Optional[models.PageAccount]:
    """S6 product-slot cap enforcement — increment `product_slots_used` by 1
    only if a free slot exists. Returns the account on success; returns None
    if the account row is missing or the cap is already reached (caller must
    treat None as "slot rejected").
    """
    # Lock the account row so a concurrent upload can't race past the cap.
    acc = (db.query(models.PageAccount)
           .filter(models.PageAccount.page_id == page_id)
           .with_for_update()
           .first())
    if acc is None:
        return None
    if acc.product_slots_used >= acc.product_slots_purchased:
        return None
    acc.product_slots_used += 1

    from app.modules.billing.repositories import entitlement_ledger_repo
    period = entitlement_ledger_repo.get_active_period(db, page_id)
    if period is not None:
        entitlement_ledger_repo.add_entry(
            db, page_id, period.id, LedgerKind.PRODUCT_SLOT, -1,
            LedgerReason.UPLOAD_CONSUME, ref_id=ref_id,
        )

    db.commit()
    db.refresh(acc)
    return acc


def decrement_message(db: Session, page_id: uuid.UUID) -> Optional[models.PageAccount]:
    """Atomically decrement messages_remaining by 1 if > 0.

    The row is locked (SELECT ... FOR UPDATE) for the whole read-modify-write
    so concurrent worker slots can't both read the same balance and write
    the same result back (lost decrement = free message, late halt).

    S6.M11 — when the balance hits 0 and the account was ACTIVE, flip
    subscription_state to HALTED so downstream LLM gates short-circuit.
    Server_paid_until is NOT touched here — HALTED still has valid server
    time; only GRACE (S6.M14) means the server has expired.
    """
    acc = (db.query(models.PageAccount)
           .filter(models.PageAccount.page_id == page_id)
           .with_for_update()
           .first())
    if acc is None:
        return None
    if acc.messages_remaining <= 0:
        db.commit()  # release the row lock
        return acc
    acc.messages_remaining -= 1

    from app.modules.billing.repositories import entitlement_ledger_repo
    period = entitlement_ledger_repo.get_active_period(db, page_id)
    if period is not None:
        entitlement_ledger_repo.add_entry(
            db, page_id, period.id, LedgerKind.MESSAGE, -1,
            LedgerReason.MESSAGE_CONSUME,
        )

    invalidate_cache = False
    if acc.messages_remaining == 0 and acc.messages_depleted_at is None:
        from datetime import datetime
        acc.messages_depleted_at = datetime.utcnow()
        if acc.catalog_status == CatalogStatus.ACTIVE:
            acc.catalog_status = CatalogStatus.MESSAGES_DEPLETED
        if acc.subscription_state == SubscriptionState.ACTIVE:
            acc.subscription_state = SubscriptionState.HALTED
        # Subscription is no longer active → LLM off. `llm_enabled` mirrors
        # the subscription state end-to-end; there is no manual override.
        page = db.query(models.Page).filter(models.Page.id == page_id).first()
        if page is not None and page.llm_enabled:
            page.llm_enabled = False
        invalidate_cache = True  # state changed → gate cache is now stale
    db.commit()
    db.refresh(acc)
    if invalidate_cache:
        from app.integrations import subscription_cache
        subscription_cache.invalidate(page_id)
    return acc


def refund_product_slot(db: Session, page_id: uuid.UUID,
                        ref_id: Optional[uuid.UUID] = None) -> Optional[models.PageAccount]:
    """Give a consumed upload slot back — the product failed on our side, so
    the merchant shouldn't pay for it. Decrements `product_slots_used` (never
    below zero) and appends the matching ledger row."""
    acc = (db.query(models.PageAccount)
           .filter(models.PageAccount.page_id == page_id)
           .with_for_update()
           .first())
    if acc is None or acc.product_slots_used <= 0:
        return acc
    acc.product_slots_used -= 1

    from app.modules.billing.repositories import entitlement_ledger_repo
    period = entitlement_ledger_repo.get_active_period(db, page_id)
    if period is not None:
        entitlement_ledger_repo.add_entry(
            db, page_id, period.id, LedgerKind.PRODUCT_SLOT, 1,
            LedgerReason.FAILED_PRODUCT_REFUND, ref_id=ref_id,
        )

    db.commit()
    db.refresh(acc)
    return acc


def allocated_product_slots(db: Session, states, exclude_page_id: uuid.UUID | None = None) -> int:
    """Product slots held by the pages whose subscription is in one of `states` (deleted catalogs excluded)."""
    q = (db.query(models.PageAccount.product_slots_purchased)
         .filter(models.PageAccount.subscription_state.in_(states))
         .filter(models.PageAccount.catalog_status != "deleted"))
    if exclude_page_id is not None:
        q = q.filter(models.PageAccount.page_id != exclude_page_id)
    return sum(r[0] or 0 for r in q.all())
