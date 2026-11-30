"""The super admin's one-screen summary of the whole project.

Everything is a few COUNT / SUM queries (no per-page loops). Lifetime order totals come from order_totals, so
they still include orders that already left the system and Pages that were deleted.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import String, cast, distinct, func
from sqlalchemy.orm import Session

from app import models
from app.constants import OrderStatus, ReviewStatus, SubscriptionState
from app.modules.customers.services import order_totals


def _count(db: Session, col, *where) -> int:
    return int(db.query(func.count(col)).filter(*where).scalar() or 0)


def _pages(db: Session, now: datetime) -> dict:
    P, A = models.Page, models.PageAccount
    by_state = {str(getattr(k, "value", k)): n for k, n in
                db.query(A.subscription_state, func.count(A.id)).group_by(A.subscription_state).all()}
    total = _count(db, P.id)
    active = by_state.get(SubscriptionState.ACTIVE.value, 0)
    return {"total": total, "meta_connected": _count(db, P.id, P.is_meta_connected.is_(True)),
            "bot_on": _count(db, P.id, P.llm_enabled.is_(True)),
            "new_7_days": _count(db, P.id, P.created_at >= now - timedelta(days=7)),
            "subscription": {"active": active, "grace": by_state.get(SubscriptionState.GRACE.value, 0),
                             "halted": by_state.get(SubscriptionState.HALTED.value, 0),
                             "inactive": max(total - active - by_state.get(SubscriptionState.GRACE.value, 0)
                                             - by_state.get(SubscriptionState.HALTED.value, 0), 0)}}


def _orders(db: Session) -> dict:
    Od = models.Order
    live = {str(getattr(k, "value", k)): n for k, n in db.query(Od.status, func.count(Od.id)).group_by(Od.status).all()}
    top = (db.query(models.Page.id, models.Page.page_name, models.Page.orders_completed, models.Page.sales_completed)
           .filter(models.Page.orders_completed > 0).order_by(models.Page.orders_completed.desc()).limit(5).all())
    life = order_totals.lifetime(db)
    return {"completed_total": life["orders"], "sales_total": life["sales"],
            "in_system": {"to_review": live.get(OrderStatus.AWAITING_ADMIN_REVIEW.value, 0),
                          "payment_to_fix": live.get(OrderStatus.AWAITING_PAYMENT_CORRECTION.value, 0),
                          "preorder": live.get(OrderStatus.PREORDER.value, 0),
                          "confirmed_waiting_export": live.get(OrderStatus.CONFIRMED.value, 0)},
            "top_pages": [{"id": str(r.id), "page_name": r.page_name, "completed": int(r.orders_completed),
                           "sales": float(r.sales_completed)} for r in top]}


def _products(db: Session) -> dict:
    Pr = models.Product
    group = func.coalesce(Pr.group_key, cast(Pr.id, String))
    return {"total": int(db.query(func.count(distinct(group))).scalar() or 0),
            "live": int(db.query(func.count(distinct(group))).filter(Pr.review_status == ReviewStatus.LIVE).scalar() or 0),
            "in_review": _count(db, Pr.id, Pr.review_status.in_([ReviewStatus.SUBMITTED, ReviewStatus.PROCESSING])),
            "failed": _count(db, Pr.id, Pr.review_status == ReviewStatus.FAILED)}


def _team(db: Session) -> dict:
    A, R = models.Admin, models.ManagerRequest
    return {"managers": _count(db, A.id, A.role == "manager", A.is_active.is_(True)),
            "manager_requests_pending": _count(db, R.id, R.status == "pending"),
            "deletion_requests_pending": _count(db, models.AccountDeletionRequest.id,
                                                models.AccountDeletionRequest.status == "pending")}


def overview(db: Session) -> dict:
    now = datetime.utcnow()
    return {"pages": _pages(db, now), "orders": _orders(db), "products": _products(db), "team": _team(db),
            "generated_at": now}
