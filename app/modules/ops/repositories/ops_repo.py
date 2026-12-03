"""Data access for the Log Portal / System Monitor (N50): grouped errors,
access tokens + their audit trail, ops settings and database stats."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import func, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app import models


# ── Errors ─────────────────────────────────────────────────────────────────

def upsert_error(db: Session, fingerprint: str, *, source: str, error_type: str, message: str,
                 location: str | None, traceback: str | None, request_id: str | None) -> int:
    """Insert or bump the group. Returns its count after this one (1 = a new kind of error)."""
    now = datetime.utcnow()
    stmt = insert(models.SystemErrorGroup).values(
        id=uuid.uuid4(), fingerprint=fingerprint, source=source, error_type=error_type,
        message=message, location=location, traceback=traceback, last_request_id=request_id,
        count=1, first_seen=now, last_seen=now,
    ).on_conflict_do_update(
        index_elements=[models.SystemErrorGroup.fingerprint],
        set_={
            "count": models.SystemErrorGroup.count + 1,
            "last_seen": now,
            "message": message,
            "traceback": traceback,
            "last_request_id": request_id,
        },
    ).returning(models.SystemErrorGroup.count)
    count = db.execute(stmt).scalar_one()
    db.commit()
    return int(count)


def list_errors(db: Session, *, source: str | None = None, since: datetime | None = None,
                limit: int = 100) -> list[models.SystemErrorGroup]:
    q = db.query(models.SystemErrorGroup)
    if source:
        q = q.filter(models.SystemErrorGroup.source == source)
    if since:
        q = q.filter(models.SystemErrorGroup.last_seen >= since)
    return q.order_by(models.SystemErrorGroup.last_seen.desc()).limit(limit).all()


ERROR_SORTS = {"last_seen": models.SystemErrorGroup.last_seen, "count": models.SystemErrorGroup.count,
               "first_seen": models.SystemErrorGroup.first_seen, "error_type": models.SystemErrorGroup.error_type}


def list_errors_page(db: Session, params, *, source: str | None = None, since: datetime | None = None):
    """(one page of error groups, total): search type, message and location; sort last_seen (default), count,
    first_seen, error_type."""
    from app.core.list_query import paginate, search, sorted_by  # noqa: PLC0415
    E = models.SystemErrorGroup
    q = db.query(E)
    if source:
        q = q.filter(E.source == source)
    if since:
        q = q.filter(E.last_seen >= since)
    q = search(q, params.q, E.error_type, E.message, E.location)
    q = sorted_by(q, params, ERROR_SORTS, default="last_seen", tiebreak=E.id)
    return paginate(q, params)


def get_error(db: Session, error_id: uuid.UUID) -> Optional[models.SystemErrorGroup]:
    return db.query(models.SystemErrorGroup).filter(models.SystemErrorGroup.id == error_id).first()


def delete_error(db: Session, error_id: uuid.UUID) -> bool:
    n = db.query(models.SystemErrorGroup).filter(models.SystemErrorGroup.id == error_id).delete()
    db.commit()
    return bool(n)


def prune_errors(db: Session, before: datetime) -> int:
    """Delete old error groups. Caller commits."""
    return db.query(models.SystemErrorGroup).filter(models.SystemErrorGroup.last_seen < before).delete()


# ── Access tokens ──────────────────────────────────────────────────────────

def first_admin(db: Session) -> Optional[models.Admin]:
    return (db.query(models.Admin).filter(models.Admin.role == "super_admin")
            .order_by(models.Admin.created_at).first())


def add_token(db: Session, token: models.OpsToken) -> models.OpsToken:
    db.add(token)
    db.commit()
    db.refresh(token)
    return token


def save(db: Session, obj) -> None:
    db.commit()
    db.refresh(obj)


def get_token(db: Session, token_id: uuid.UUID) -> Optional[models.OpsToken]:
    return db.query(models.OpsToken).filter(models.OpsToken.id == token_id).first()


def get_token_by_hash(db: Session, token_hash: str) -> Optional[models.OpsToken]:
    return db.query(models.OpsToken).filter(models.OpsToken.token_hash == token_hash).first()


def list_tokens(db: Session) -> list[models.OpsToken]:
    return db.query(models.OpsToken).order_by(models.OpsToken.created_at.desc()).all()


def delete_token(db: Session, token: models.OpsToken) -> None:
    db.delete(token)
    db.commit()


def add_access_log(db: Session, token_id: uuid.UUID, path: str, ip: str | None) -> None:
    db.add(models.OpsAccessLog(token_id=token_id, path=path[:300], ip=ip))
    db.commit()


def list_access_logs(db: Session, token_id: uuid.UUID, limit: int = 50) -> list[models.OpsAccessLog]:
    return (db.query(models.OpsAccessLog)
            .filter(models.OpsAccessLog.token_id == token_id)
            .order_by(models.OpsAccessLog.created_at.desc()).limit(limit).all())


def prune_access_logs(db: Session, before: datetime) -> int:
    """Delete old token audit rows. Caller commits."""
    return db.query(models.OpsAccessLog).filter(models.OpsAccessLog.created_at < before).delete()


# ── Settings (GlobalConfig keys) ───────────────────────────────────────────

def get_config(db: Session, key: str) -> Optional[str]:
    row = db.query(models.GlobalConfig).filter(models.GlobalConfig.key == key).first()
    return row.value if row else None


def set_config(db: Session, key: str, value: str, description: str | None = None) -> None:
    row = db.query(models.GlobalConfig).filter(models.GlobalConfig.key == key).first()
    if row is None:
        db.add(models.GlobalConfig(key=key, value=value, description=description))
    else:
        row.value = value
    db.commit()


# ── Database stats ─────────────────────────────────────────────────────────

def ping(db: Session) -> None:
    db.execute(text("SELECT 1"))


def database_size_bytes(db: Session) -> int:
    return int(db.execute(text("SELECT pg_database_size(current_database())")).scalar() or 0)


# ── Bot Tester ─────────────────────────────────────────────────────────────

def list_sellable_products_for_tester(db: Session, page_id: uuid.UUID, limit: int = 200) -> list[dict]:
    """The Page's products the bot can serve, for the Bot Tester: name, category, prices and an
    availability word. Never the stock number."""
    from app.constants import ReviewStatus, SaleStatus  # noqa: PLC0415
    backorder = bool(
        db.query(models.BusinessProfile.backorder_enabled).filter(models.BusinessProfile.page_id == page_id).scalar()
    )
    rows = (
        db.query(models.Product)
        .filter(models.Product.page_id == page_id, models.Product.review_status == ReviewStatus.LIVE,
                models.Product.sale_status == SaleStatus.CONTINUE)
        .order_by(models.Product.product_name).limit(limit).all()
    )
    return [{
        "name": p.product_name, "category": p.category,
        "price": float(p.price) if p.price is not None else None,
        "discount_price": float(p.discount_price) if p.discount_price is not None else None,
        "availability": "in_stock" if int(p.stock or 0) > 0 else ("preorder" if backorder else "out_of_stock"),
    } for p in rows]


def find_pages_with_live_counts(db: Session, term: str, limit: int,
                                page_id: uuid.UUID | None = None) -> list[tuple[models.Page, int]]:
    """Pages whose name or username contains `term`, each with the number of
    products the bot can serve (review_status = live)."""
    from app.constants import ReviewStatus  # noqa: PLC0415
    from sqlalchemy import Text, cast  # noqa: PLC0415
    product_key = func.coalesce(models.Product.group_key, cast(models.Product.id, Text))   # variants count once
    live = (db.query(models.Product.page_id, func.count(func.distinct(product_key)).label("n"))
            .filter(models.Product.review_status == ReviewStatus.LIVE)
            .group_by(models.Product.page_id).subquery())
    query = db.query(models.Page, func.coalesce(live.c.n, 0)).outerjoin(live, live.c.page_id == models.Page.id)
    if page_id is not None:
        query = query.filter(models.Page.id == page_id)
    term = (term or "").strip()
    if term:
        like = f"%{term}%"
        query = query.filter(models.Page.page_name.ilike(like) | models.Page.page_username.ilike(like))
    return [(p, int(n)) for p, n in query.order_by(models.Page.page_name).limit(limit).all()]
