"""Read-only access tokens for the System Monitor API (N50).

Format: `nxops_<43 url-safe chars>`. Only the SHA-256 is stored, so a
database leak does not leak usable tokens; the plain token is returned once
at create / regenerate time. Regenerate replaces the secret on the same row,
so the old token stops working immediately.
"""
from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.modules.ops.repositories import ops_repo

TOKEN_PREFIX = "nxops_"
ALLOWED_EXPIRY_DAYS = (7, 30, 90)
ACCESS_LOG_RETENTION_DAYS = 30


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _new_secret() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def looks_like_token(raw: str | None) -> bool:
    return bool(raw) and raw.startswith(TOKEN_PREFIX)


def token_status(t: models.OpsToken) -> str:
    if t.revoked_at:
        return "revoked"
    if t.expires_at <= datetime.utcnow():
        return "expired"
    return "active"


def to_dict(t: models.OpsToken) -> dict:
    return {
        "id": str(t.id),
        "name": t.name,
        "token_prefix": t.token_prefix,
        "can_open_conversations": t.can_open_conversations,
        "status": token_status(t),
        "expires_at": t.expires_at.isoformat() + "Z",
        "revoked_at": t.revoked_at.isoformat() + "Z" if t.revoked_at else None,
        "last_used_at": t.last_used_at.isoformat() + "Z" if t.last_used_at else None,
        "last_used_ip": t.last_used_ip,
        "created_at": t.created_at.isoformat() + "Z" if t.created_at else None,
    }


def create(db: Session, name: str, expires_in_days: int, can_open_conversations: bool) -> tuple[models.OpsToken, str]:
    raw = _new_secret()
    token = ops_repo.add_token(db, models.OpsToken(
        name=name.strip(),
        token_hash=_hash(raw),
        token_prefix=raw[:len(TOKEN_PREFIX) + 6],
        can_open_conversations=can_open_conversations,
        expires_at=datetime.utcnow() + timedelta(days=expires_in_days),
    ))
    return token, raw


def _get_or_404(db: Session, token_id: uuid.UUID) -> models.OpsToken:
    token = ops_repo.get_token(db, token_id)
    if token is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Token not found.")
    return token


def regenerate(db: Session, token_id: uuid.UUID, expires_in_days: int | None) -> tuple[models.OpsToken, str]:
    token = _get_or_404(db, token_id)
    raw = _new_secret()
    token.token_hash = _hash(raw)
    token.token_prefix = raw[:len(TOKEN_PREFIX) + 6]
    token.revoked_at = None
    token.last_used_at = None
    token.last_used_ip = None
    days = expires_in_days or max(1, (token.expires_at - token.created_at).days)
    token.expires_at = datetime.utcnow() + timedelta(days=days)
    ops_repo.save(db, token)
    return token, raw


def revoke(db: Session, token_id: uuid.UUID) -> models.OpsToken:
    token = _get_or_404(db, token_id)
    if token.revoked_at is None:
        token.revoked_at = datetime.utcnow()
        ops_repo.save(db, token)
    return token


def delete(db: Session, token_id: uuid.UUID) -> None:
    ops_repo.delete_token(db, _get_or_404(db, token_id))


def list_all(db: Session) -> list[models.OpsToken]:
    return ops_repo.list_tokens(db)


def authenticate(db: Session, raw: str, path: str, ip: str | None) -> models.OpsToken | None:
    """Valid, unexpired, unrevoked token → the row (usage recorded); else None."""
    token = ops_repo.get_token_by_hash(db, _hash(raw))
    if token is None or token_status(token) != "active":
        return None
    token.last_used_at = datetime.utcnow()
    token.last_used_ip = ip
    ops_repo.save(db, token)
    ops_repo.add_access_log(db, token.id, path, ip)
    return token


def access_log(db: Session, token_id: uuid.UUID, limit: int = 50) -> list[dict]:
    _get_or_404(db, token_id)
    return [{"path": r.path, "ip": r.ip, "at": r.created_at.isoformat() + "Z"}
            for r in ops_repo.list_access_logs(db, token_id, limit)]


def prune_access_logs(db: Session) -> int:
    return ops_repo.prune_access_logs(db, datetime.utcnow() - timedelta(days=ACCESS_LOG_RETENTION_DAYS))
