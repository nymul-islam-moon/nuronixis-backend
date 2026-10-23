import uuid
from decimal import Decimal
from typing import Optional
from sqlalchemy.orm import Session
from app import models


def get(db: Session, page_id: uuid.UUID, subscription_period_id: uuid.UUID) -> Optional[models.PageCostSummary]:
    return (db.query(models.PageCostSummary)
            .filter(models.PageCostSummary.page_id == page_id,
                    models.PageCostSummary.subscription_period_id == subscription_period_id)
            .first())


def _get_or_create_locked(db: Session, page_id: uuid.UUID,
                          subscription_period_id: uuid.UUID) -> models.PageCostSummary:
    """Row-locked get-or-create, same pattern as page_account_repo's
    with_for_update. Two products for the same page finishing enrichment at
    the same time used to both see "no row yet" and both INSERT, colliding
    on the (page_id, subscription_period_id) primary key and poisoning the
    caller's session. Locking the existing row (or racing safely on create)
    closes that window."""
    row = (
        db.query(models.PageCostSummary)
        .filter(models.PageCostSummary.page_id == page_id,
                models.PageCostSummary.subscription_period_id == subscription_period_id)
        .with_for_update()
        .first()
    )
    if row is not None:
        return row

    # No row yet. Insert speculatively; if a concurrent caller won the race
    # between our lookup and this insert, fall back to a locked re-read
    # instead of raising — this is the one case with_for_update alone can't
    # prevent (the row doesn't exist yet to lock).
    row = models.PageCostSummary(
        page_id=page_id,
        subscription_period_id=subscription_period_id,
        total_cost_usd=Decimal("0"), total_cost_bdt=Decimal("0"),
        product_count=0,
    )
    db.add(row)
    try:
        db.flush()
    except Exception:
        db.rollback()
        row = (
            db.query(models.PageCostSummary)
            .filter(models.PageCostSummary.page_id == page_id,
                    models.PageCostSummary.subscription_period_id == subscription_period_id)
            .with_for_update()
            .first()
        )
    return row


def add_product_cost(db: Session, *, page_id: uuid.UUID, subscription_period_id: uuid.UUID,
                     product_id: uuid.UUID, cost_usd: Decimal, cost_bdt: Decimal) -> models.PageCostSummary:
    """Upsert: roll one product's finished-enrichment cost into the page's
    running total/max/min for its current subscription period."""
    row = _get_or_create_locked(db, page_id, subscription_period_id)

    row.total_cost_usd = (row.total_cost_usd or Decimal("0")) + cost_usd
    row.total_cost_bdt = (row.total_cost_bdt or Decimal("0")) + cost_bdt
    row.product_count = (row.product_count or 0) + 1

    if row.max_cost_usd is None or cost_usd > row.max_cost_usd:
        row.max_cost_usd = cost_usd
        row.max_cost_bdt = cost_bdt
        row.max_product_id = product_id

    if row.min_cost_usd is None or cost_usd < row.min_cost_usd:
        row.min_cost_usd = cost_usd
        row.min_cost_bdt = cost_bdt
        row.min_product_id = product_id

    db.commit()
    db.refresh(row)
    return row


def add_batch_cost(db: Session, *, page_id: uuid.UUID, subscription_period_id: uuid.UUID,
                   cost_usd: Decimal, cost_bdt: Decimal) -> models.PageCostSummary:
    """Upsert: roll a bulk-upload batch's cost into the page's total only.
    No single-product cost exists in the batch pipeline, so max/min are left
    untouched here — they only reflect the single-approve pipeline."""
    row = _get_or_create_locked(db, page_id, subscription_period_id)

    row.total_cost_usd = (row.total_cost_usd or Decimal("0")) + cost_usd
    row.total_cost_bdt = (row.total_cost_bdt or Decimal("0")) + cost_bdt

    db.commit()
    db.refresh(row)
    return row
