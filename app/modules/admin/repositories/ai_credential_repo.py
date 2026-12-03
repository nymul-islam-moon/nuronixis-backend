"""Repository for the AI API keys (`ai_credentials`)."""
from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy.orm import Session

from app import models

C = models.AiCredential


KEY_SORTS = {"created_at": C.created_at, "label": C.label, "status": C.status, "is_active": C.is_active}


def list_page(db: Session, params):
    """(one page of keys, total): search label, status and the last 4 characters; sort created_at (default,
    oldest first), label, status or is_active."""
    from app.core.list_query import paginate, search, sorted_by  # noqa: PLC0415
    q = search(db.query(C), params.q, C.label, C.status, C.key_hint)
    q = sorted_by(q, params, KEY_SORTS, default="created_at", tiebreak=C.id, default_order="asc")
    return paginate(q, params)


def get(db: Session, credential_id: uuid.UUID) -> Optional[C]:
    return db.query(C).filter(C.id == credential_id).first()


def get_active(db: Session) -> Optional[C]:
    return db.query(C).filter(C.is_active.is_(True)).first()


def count(db: Session) -> int:
    return db.query(C).count()


def add(db: Session, row: C) -> None:
    db.add(row)


def delete(db: Session, row: C) -> None:
    db.delete(row)


def clear_active(db: Session) -> None:
    """Switch every key off (done before one is switched on: only one row may be active)."""
    db.query(C).filter(C.is_active.is_(True)).update({C.is_active: False}, synchronize_session=False)
    db.flush()
