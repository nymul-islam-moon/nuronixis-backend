"""Repository for the grouped AI API errors (`ai_api_errors`)."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models

E = models.AiApiError


def get_by_fingerprint(db: Session, fingerprint: str) -> Optional[E]:
    return db.query(E).filter(E.fingerprint == fingerprint).first()


def add(db: Session, row: E) -> None:
    db.add(row)


ERROR_SORTS = {"last_seen": E.last_seen, "first_seen": E.first_seen, "count": E.count, "kind": E.kind}


def list_page(db: Session, params):
    """(one page of grouped errors, total): search key label, kind and message; sort last_seen (default,
    newest first), first_seen, count or kind."""
    from app.core.list_query import paginate, search, sorted_by  # noqa: PLC0415
    q = search(db.query(E), params.q, E.key_label, E.kind, E.message)
    q = sorted_by(q, params, ERROR_SORTS, default="last_seen", tiebreak=E.id)
    return paginate(q, params)


def count_since(db: Session, since: datetime) -> int:
    """How many failed calls were recorded since `since` (sum of the counts of rows seen since then)."""
    return int(db.query(func.coalesce(func.sum(E.count), 0)).filter(E.last_seen >= since).scalar() or 0)


def clear(db: Session) -> int:
    return db.query(E).delete(synchronize_session=False)


def prune_before(db: Session, cutoff: datetime) -> int:
    return db.query(E).filter(E.last_seen < cutoff).delete(synchronize_session=False)
