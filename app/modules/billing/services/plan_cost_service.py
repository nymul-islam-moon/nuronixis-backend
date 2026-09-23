"""Combined worst-case cost + profit for ONE subscription plan (BundlePack).

Every piece this file combines already existed separately:
  - message_cost_service.worst_case_message_cost()   — LLM cost ceiling per customer message
  - product_cost_service.worst_case_product_llm_cost() — LLM cost ceiling per product upload
  - server_capacity_service.get_capacity()            — real per-product storage cost
  - settings.total_workers / SERVER_PRICE_BDT         — real worker-share cost

None of them were ever combined into one number checked against a plan's
price_bdt, so a plan could be created with no signal at all about whether it
can lose money — see the 2026-09-23 conversation that found this gap: the
Trial plan (৳1000 / 10 days / 1000 messages / 10 products / worker_weight=3)
looks profitable on messages alone (worst case ~৳966 of 1000) but the
worker-share cost alone is ~৳600 for that plan's 10-day window, because
worker_weight=3 out of a 5-worker room claims 60% of the whole server's
capacity — a cost no existing check surfaced.

This is a worst-case ceiling, same principle as the two cost services it
combines: deterministic, computable with zero live traffic, and the number
you must clear before trusting an averages-based estimate once real usage
data exists.
"""
from dataclasses import dataclass
from typing import Optional

from sqlalchemy.orm import Session

from app.core.settings import settings
from app.modules.billing.services import message_cost_service, product_cost_service, server_capacity_service


@dataclass
class PlanCostBreakdown:
    configured: bool
    message_cost_bdt: float
    product_cost_bdt: float
    storage_cost_bdt: float
    worker_cost_bdt: float
    total_cost_bdt: float
    price_bdt: int
    profit_bdt: float
    margin_pct: Optional[float]   # None when price is 0 (avoid div/0)
    verdict: str                  # "losing" | "thin" | "healthy" | "unconfigured"
    message: Optional[str]


# Below this margin (worst-case profit / price), a plan is flagged "thin"
# rather than "healthy" — same spirit as the 20% safety margin discussed for
# launch pricing: worst-case cost is a ceiling, not a guarantee of no
# surprises (OpenAI price changes, USD/BDT rate moves), so a wafer-thin
# worst-case margin is a real risk even though it's technically positive.
_THIN_MARGIN_PCT = 20.0


def compute_plan_cost(
    db: Session,
    price_bdt: int,
    duration_days: int,
    base_messages: int,
    max_products: int,
    worker_weight: int,
) -> PlanCostBreakdown:
    """Worst-case total cost of running ONE subscription on this plan for its
    full duration, and whether price_bdt actually covers it."""
    usd_to_bdt = message_cost_service.usd_to_bdt_rate()

    # 1. Messages — worst case, every message in the allowance at ceiling cost.
    msg_breakdown = message_cost_service.worst_case_message_cost(usd_to_bdt)
    message_cost_bdt = msg_breakdown.total_bdt * base_messages

    # 2. Products — worst case, every uploaded product enriched at ceiling cost.
    product_breakdown = product_cost_service.worst_case_product_llm_cost(usd_to_bdt)
    product_cost_bdt = product_breakdown.total_bdt * max_products

    # 3. Storage — real per-product footprint x real cost/GB, for this plan's
    #    own duration (capacity service prices a product slot over the
    #    SERVER's duration_days; scale to this plan's actual window).
    cap = server_capacity_service.get_capacity(db)
    if not cap.configured:
        return PlanCostBreakdown(
            configured=False, message_cost_bdt=0, product_cost_bdt=0,
            storage_cost_bdt=0, worker_cost_bdt=0, total_cost_bdt=0,
            price_bdt=price_bdt, profit_bdt=0, margin_pct=None,
            verdict="unconfigured",
            message="Server not configured yet — set SERVER_SIZE_GB/SERVER_PRICE_BDT/SERVER_DURATION_DAYS in .env first.",
        )
    storage_cost_per_day_per_product = cap.cost_per_product_bdt / cap.server.duration_days
    storage_cost_bdt = storage_cost_per_day_per_product * max_products * duration_days

    # 4. Worker share — this plan's weight as a fraction of the whole
    #    worker room, apportioned across its own duration. This is the piece
    #    that was previously missing from every profitability discussion —
    #    slots_for_plan only ever checked WHETHER room exists, never what a
    #    plan's share of the room actually costs in BDT.
    if not settings.server_configured or not settings.server_fully_configured:
        return PlanCostBreakdown(
            configured=False, message_cost_bdt=message_cost_bdt, product_cost_bdt=product_cost_bdt,
            storage_cost_bdt=storage_cost_bdt, worker_cost_bdt=0, total_cost_bdt=0,
            price_bdt=price_bdt, profit_bdt=0, margin_pct=None,
            verdict="unconfigured",
            message="Server not fully configured yet — set SERVER_CORES in .env first.",
        )
    total_workers = settings.total_workers
    worker_cost_per_day = (settings.SERVER_PRICE_BDT / settings.SERVER_DURATION_DAYS) * (
        worker_weight / total_workers if total_workers > 0 else 0
    )
    worker_cost_bdt = worker_cost_per_day * duration_days

    total_cost_bdt = message_cost_bdt + product_cost_bdt + storage_cost_bdt + worker_cost_bdt
    profit_bdt = price_bdt - total_cost_bdt
    margin_pct = (profit_bdt / price_bdt * 100) if price_bdt > 0 else None

    if profit_bdt < 0:
        verdict = "losing"
        message = (
            f"This plan's worst-case cost (৳{total_cost_bdt:.2f}) exceeds its price (৳{price_bdt}) — "
            f"it can lose money even without any abuse, just from normal worst-case usage. "
            f"Raise the price, lower base_messages/max_products/worker_weight, or extend duration less."
        )
    elif margin_pct is not None and margin_pct < _THIN_MARGIN_PCT:
        verdict = "thin"
        message = (
            f"Worst-case margin is only {margin_pct:.1f}% (below the {_THIN_MARGIN_PCT:.0f}% safety line) — "
            f"technically profitable, but a small OpenAI price change or a run of expensive conversations "
            f"could erase this margin. Consider pricing with more headroom."
        )
    else:
        verdict = "healthy"
        message = None

    return PlanCostBreakdown(
        configured=True,
        message_cost_bdt=round(message_cost_bdt, 4),
        product_cost_bdt=round(product_cost_bdt, 4),
        storage_cost_bdt=round(storage_cost_bdt, 4),
        worker_cost_bdt=round(worker_cost_bdt, 4),
        total_cost_bdt=round(total_cost_bdt, 4),
        price_bdt=price_bdt,
        profit_bdt=round(profit_bdt, 4),
        margin_pct=round(margin_pct, 2) if margin_pct is not None else None,
        verdict=verdict,
        message=message,
    )
