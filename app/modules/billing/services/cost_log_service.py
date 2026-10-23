"""Cost-summary service — cross-module surface so other modules never import
from modules.billing.repositories directly (module-boundary rule 2)."""
import uuid
from decimal import Decimal
from typing import Optional
from sqlalchemy.orm import Session
from app import models
from app.modules.billing.repositories import page_cost_summary_repo, entitlement_ledger_repo


def record_product_cost(db: Session, *, page_id: uuid.UUID, product_id: uuid.UUID,
                        cost_usd: Decimal, cost_bdt: Decimal) -> Optional[models.PageCostSummary]:
    """Roll a just-enriched product's cost into its page's current
    subscription period summary. No-op (returns None) if the page has no
    active subscription period — cost with nothing to attribute it to."""
    period = entitlement_ledger_repo.get_active_period(db, page_id)
    if period is None:
        return None
    return page_cost_summary_repo.add_product_cost(
        db, page_id=page_id, subscription_period_id=period.id,
        product_id=product_id, cost_usd=cost_usd, cost_bdt=cost_bdt,
    )


def record_batch_cost(db: Session, *, page_id: uuid.UUID,
                      cost_usd: Decimal, cost_bdt: Decimal) -> Optional[models.PageCostSummary]:
    """Roll a bulk-upload batch's cost into its page's current subscription
    period summary (total only, no per-product max/min from this path)."""
    period = entitlement_ledger_repo.get_active_period(db, page_id)
    if period is None:
        return None
    return page_cost_summary_repo.add_batch_cost(
        db, page_id=page_id, subscription_period_id=period.id,
        cost_usd=cost_usd, cost_bdt=cost_bdt,
    )


def get_current_summary(db: Session, page_id: uuid.UUID) -> dict:
    """Total/max/min/avg cost for the page's CURRENT subscription period.
    Returns zeroed fields if the page has no active period or no cost yet."""
    period = entitlement_ledger_repo.get_active_period(db, page_id)
    if period is None:
        return {
            "subscription_period_id": None,
            "total_cost_usd": 0.0, "total_cost_bdt": 0.0,
            "max_cost_usd": None, "max_cost_bdt": None, "max_product_id": None,
            "min_cost_usd": None, "min_cost_bdt": None, "min_product_id": None,
            "avg_cost_usd": None, "avg_cost_bdt": None,
            "product_count": 0,
        }

    row = page_cost_summary_repo.get(db, page_id, period.id)
    if row is None:
        return {
            "subscription_period_id": str(period.id),
            "total_cost_usd": 0.0, "total_cost_bdt": 0.0,
            "max_cost_usd": None, "max_cost_bdt": None, "max_product_id": None, "max_product_name": None,
            "min_cost_usd": None, "min_cost_bdt": None, "min_product_id": None, "min_product_name": None,
            "avg_cost_usd": None, "avg_cost_bdt": None,
            "product_count": 0,
        }

    def _product_name(product_id: Optional[uuid.UUID]) -> Optional[str]:
        if product_id is None:
            return None
        product = db.query(models.Product.product_name).filter(models.Product.id == product_id).first()
        return product[0] if product else None

    avg_usd = float(row.total_cost_usd) / row.product_count if row.product_count else None
    avg_bdt = float(row.total_cost_bdt) / row.product_count if row.product_count else None
    return {
        "subscription_period_id": str(period.id),
        "total_cost_usd": float(row.total_cost_usd or 0),
        "total_cost_bdt": float(row.total_cost_bdt or 0),
        "max_cost_usd": float(row.max_cost_usd) if row.max_cost_usd is not None else None,
        "max_cost_bdt": float(row.max_cost_bdt) if row.max_cost_bdt is not None else None,
        "max_product_id": str(row.max_product_id) if row.max_product_id else None,
        "max_product_name": _product_name(row.max_product_id),
        "min_cost_usd": float(row.min_cost_usd) if row.min_cost_usd is not None else None,
        "min_cost_bdt": float(row.min_cost_bdt) if row.min_cost_bdt is not None else None,
        "min_product_id": str(row.min_product_id) if row.min_product_id else None,
        "min_product_name": _product_name(row.min_product_id),
        "avg_cost_usd": avg_usd,
        "avg_cost_bdt": avg_bdt,
        "product_count": row.product_count or 0,
    }
