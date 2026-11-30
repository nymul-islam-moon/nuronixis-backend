"""The super admin's one-screen summary of the whole project.

Everything is a few COUNT / SUM queries (no per-page loops). Lifetime totals come from order_totals, so they
still include orders that already left the system and Pages that were deleted. "Satisfied" Pages are Pages that
have at least one confirmed order; "satisfied customers" are the different customers those orders served.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.constants import OrderStatus, SubscriptionState
from app.modules.admin.repositories import overview_repo as repo
from app.modules.customers.services import order_totals


def _pages(db: Session, now: datetime) -> dict:
    c = repo.page_counts(db, now - timedelta(days=7))
    by_state = repo.subscription_counts(db)
    active = by_state.get(SubscriptionState.ACTIVE.value, 0)
    grace = by_state.get(SubscriptionState.GRACE.value, 0)
    halted = by_state.get(SubscriptionState.HALTED.value, 0)
    return {"total": c["total"], "satisfied": c["satisfied"], "meta_connected": c["meta_connected"],
            "bot_on": c["bot_on"], "new_7_days": c["new"],
            "subscription": {"active": active, "grace": grace, "halted": halted,
                             "inactive": max(c["total"] - active - grace - halted, 0)}}


def _orders(db: Session) -> dict:
    live = repo.order_status_counts(db)
    life = order_totals.lifetime(db)
    return {"completed_total": life["orders"], "sales_total": life["sales"], "satisfied_customers": life["customers"],
            "in_system": {"to_review": live.get(OrderStatus.AWAITING_ADMIN_REVIEW.value, 0),
                          "payment_to_fix": live.get(OrderStatus.AWAITING_PAYMENT_CORRECTION.value, 0),
                          "preorder": live.get(OrderStatus.PREORDER.value, 0),
                          "confirmed_waiting_export": live.get(OrderStatus.CONFIRMED.value, 0)},
            "top_pages": [{"id": str(r.id), "page_name": r.page_name, "completed": int(r.orders_completed),
                           "sales": float(r.sales_completed), "customers": int(r.customers_completed)}
                          for r in repo.top_pages(db)]}


def overview(db: Session) -> dict:
    now = datetime.utcnow()
    return {"pages": _pages(db, now), "orders": _orders(db), "products": repo.product_counts(db),
            "team": repo.team_counts(db), "generated_at": now}
