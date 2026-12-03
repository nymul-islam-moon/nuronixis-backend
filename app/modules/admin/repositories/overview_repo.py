"""Repository for the super admin's whole-project overview: counts only, no rows are loaded."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import String, cast, distinct, func
from sqlalchemy.orm import Session

from app import models
from app.constants import ReviewStatus


def _count(db: Session, col, *where) -> int:
    return int(db.query(func.count(col)).filter(*where).scalar() or 0)


def page_counts(db: Session, since: datetime) -> dict:
    P = models.Page
    return {"total": _count(db, P.id), "satisfied": _count(db, P.id, P.orders_completed > 0),
            "meta_connected": _count(db, P.id, P.is_meta_connected.is_(True)),
            "bot_on": _count(db, P.id, P.llm_enabled.is_(True)), "new": _count(db, P.id, P.created_at >= since)}


def subscription_counts(db: Session) -> dict:
    A = models.PageAccount
    return {str(getattr(k, "value", k)): n for k, n in
            db.query(A.subscription_state, func.count(A.id)).group_by(A.subscription_state).all()}


def order_status_counts(db: Session) -> dict:
    Od = models.Order
    return {str(getattr(k, "value", k)): n for k, n in db.query(Od.status, func.count(Od.id)).group_by(Od.status).all()}


def top_pages(db: Session, limit: int = 5) -> list:
    P = models.Page
    return (db.query(P.id, P.page_name, P.orders_completed, P.sales_completed, P.customers_completed)
            .filter(P.orders_completed > 0).order_by(P.orders_completed.desc()).limit(limit).all())


def product_counts(db: Session) -> dict:
    Pr = models.Product
    group = func.coalesce(Pr.group_key, cast(Pr.id, String))
    return {"total": int(db.query(func.count(distinct(group))).scalar() or 0),
            "live": int(db.query(func.count(distinct(group))).filter(Pr.review_status == ReviewStatus.LIVE).scalar() or 0),
            "in_review": _count(db, Pr.id, Pr.review_status.in_([ReviewStatus.SUBMITTED, ReviewStatus.PROCESSING])),
            "failed": _count(db, Pr.id, Pr.review_status == ReviewStatus.FAILED)}


def team_counts(db: Session) -> dict:
    A, R, D = models.Admin, models.ManagerRequest, models.AccountDeletionRequest
    return {"managers": _count(db, A.id, A.role == "manager", A.is_active.is_(True)),
            "manager_requests_pending": _count(db, R.id, R.status == "pending"),
            "deletion_requests_pending": _count(db, D.id, D.status == "pending")}
