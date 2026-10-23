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
                 location: str | None, traceback: str | None, request_id: str | None) -> None:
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
    )
    db.execute(stmt)
    db.commit()


def list_errors(db: Session, *, source: str | None = None, since: datetime | None = None,
                limit: int = 100) -> list[models.SystemErrorGroup]:
    q = db.query(models.SystemErrorGroup)
    if source:
        q = q.filter(models.SystemErrorGroup.source == source)
    if since:
        q = q.filter(models.SystemErrorGroup.last_seen >= since)
    return q.order_by(models.SystemErrorGroup.last_seen.desc()).limit(limit).all()


def get_error(db: Session, error_id: uuid.UUID) -> Optional[models.SystemErrorGroup]:
    return db.query(models.SystemErrorGroup).filter(models.SystemErrorGroup.id == error_id).first()


def delete_error(db: Session, error_id: uuid.UUID) -> bool:
    n = db.query(models.SystemErrorGroup).filter(models.SystemErrorGroup.id == error_id).delete()
    db.commit()
    return bool(n)


def prune_errors(db: Session, before: datetime) -> int:
    n = db.query(models.SystemErrorGroup).filter(models.SystemErrorGroup.last_seen < before).delete()
    db.commit()
    return n


# ── Access tokens ──────────────────────────────────────────────────────────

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
    delete_grants_of_token(db, token.id)     # a grant cannot outlive its token (N65)
    db.delete(token)
    db.commit()


def add_access_log(db: Session, token_id: uuid.UUID, path: str, ip: str | None,
                   grant_id: uuid.UUID | None = None) -> None:
    db.add(models.OpsAccessLog(token_id=token_id, path=path[:300], ip=ip, grant_id=grant_id))
    db.commit()


def list_access_logs(db: Session, token_id: uuid.UUID, limit: int = 50) -> list[models.OpsAccessLog]:
    return (db.query(models.OpsAccessLog)
            .filter(models.OpsAccessLog.token_id == token_id)
            .order_by(models.OpsAccessLog.created_at.desc()).limit(limit).all())


def prune_access_logs(db: Session, before: datetime) -> int:
    n = db.query(models.OpsAccessLog).filter(models.OpsAccessLog.created_at < before).delete()
    db.commit()
    return n


# ── Conversation grants (N64) ──────────────────────────────────────────────

def add_grant(db: Session, grant: models.OpsConversationGrant) -> models.OpsConversationGrant:
    db.add(grant)
    db.commit()
    db.refresh(grant)
    return grant


def get_grant(db: Session, grant_id: uuid.UUID) -> Optional[models.OpsConversationGrant]:
    return db.query(models.OpsConversationGrant).filter(models.OpsConversationGrant.id == grant_id).first()


def get_grant_by_hash(db: Session, token_hash: str) -> Optional[models.OpsConversationGrant]:
    return (db.query(models.OpsConversationGrant)
            .filter(models.OpsConversationGrant.token_hash == token_hash).first())


def list_grants(db: Session) -> list[models.OpsConversationGrant]:
    return db.query(models.OpsConversationGrant).order_by(models.OpsConversationGrant.created_at.desc()).all()


def delete_grant(db: Session, grant: models.OpsConversationGrant) -> None:
    db.delete(grant)
    db.commit()


def prune_grants(db: Session, before: datetime) -> int:
    """Grants whose token is gone, expired or was revoked before `before` — or that
    were revoked themselves before then — are of no use any more."""
    G, T = models.OpsConversationGrant, models.OpsToken
    dead_tokens = db.query(T.id).filter((T.expires_at < before) | (T.revoked_at < before))
    n = (db.query(G).filter((G.token_id.is_(None)) | (G.revoked_at < before)
                            | G.token_id.in_(dead_tokens)
                            | ~G.token_id.in_(db.query(T.id)))
         .delete(synchronize_session=False))
    db.commit()
    return n


def delete_grants_of_token(db: Session, token_id: uuid.UUID) -> None:
    db.query(models.OpsConversationGrant).filter(models.OpsConversationGrant.token_id == token_id).delete()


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

def find_pages_with_live_counts(db: Session, term: str, limit: int) -> list[tuple[models.Page, int]]:
    """Pages whose name or username contains `term`, each with the number of
    products the bot can serve (review_status = live)."""
    from app.constants import ReviewStatus  # noqa: PLC0415
    live = (db.query(models.Product.page_id, func.count(models.Product.id).label("n"))
            .filter(models.Product.review_status == ReviewStatus.LIVE)
            .group_by(models.Product.page_id).subquery())
    query = db.query(models.Page, func.coalesce(live.c.n, 0)).outerjoin(live, live.c.page_id == models.Page.id)
    term = (term or "").strip()
    if term:
        like = f"%{term}%"
        query = query.filter(models.Page.page_name.ilike(like) | models.Page.page_username.ilike(like))
    return [(p, int(n)) for p, n in query.order_by(models.Page.page_name).limit(limit).all()]
