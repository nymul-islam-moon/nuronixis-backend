"""Conversation grants — the second token (N64).

A grant names the exact conversations a messages token may read. A
conversation is one customer message plus the bot's reply, identified by the
message id Meta gave us (`mid`). Message endpoints need BOTH tokens: the access
token (scope "messages": who, and until when) and a grant (which conversations).
The grant has no timer of its own (N65): it belongs to one messages token and is
valid exactly while that token is active; it only works together with that token.

Format: `nxcg_<43 url-safe chars>`; only the SHA-256 is stored, the token is
shown once at creation.
"""
from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.modules.bot.services import conversation_log_service
from app.modules.ops.repositories import ops_repo
from app.modules.ops.services import token_service
from app.modules.pages.services import page_service

GRANT_PREFIX = "nxcg_"
GRANT_HEADER = "X-Conversation-Grant"
MAX_CONVERSATIONS = 50


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def looks_like_grant(raw: str | None) -> bool:
    return bool(raw) and raw.startswith(GRANT_PREFIX)


def _token_of(db: Session, g: models.OpsConversationGrant) -> models.OpsToken | None:
    return ops_repo.get_token(db, g.token_id) if g.token_id else None


def grant_status(db: Session, g: models.OpsConversationGrant) -> str:
    """revoked (the grant itself) | expired / revoked / missing follow the token | active."""
    if g.revoked_at:
        return "revoked"
    token = _token_of(db, g)
    if token is None:
        return "expired"
    state = token_service.token_status(token)
    return state


def to_dict(db: Session, g: models.OpsConversationGrant) -> dict:
    token = _token_of(db, g)
    return {
        "id": str(g.id),
        "label": g.label,
        "token_prefix": g.token_prefix,
        "status": grant_status(db, g),
        "conversation_count": len(g.conversations or []),
        "token_id": str(g.token_id) if g.token_id else None,
        "token_name": token.name if token else None,
        "expires_at": token.expires_at.isoformat() + "Z" if token else None,   # the token's
        "revoked_at": g.revoked_at.isoformat() + "Z" if g.revoked_at else None,
        "last_used_at": g.last_used_at.isoformat() + "Z" if g.last_used_at else None,
        "last_used_ip": g.last_used_ip,
        "created_at": g.created_at.isoformat() + "Z" if g.created_at else None,
    }


def page_key(page: models.Page) -> str:
    return page.page_username or page.page_name or str(page.id)


def to_uuid(value) -> uuid.UUID | None:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=detail)


def create(db: Session, label: str | None, token_id: uuid.UUID,
           conversations: list[dict]) -> tuple[models.OpsConversationGrant, str]:
    """The grant belongs to an active Messages access token. Validate that every
    conversation exists in the message log right now (a conversation older than
    yesterday, or from a page with logging off, cannot be granted), then store it."""
    token = ops_repo.get_token(db, token_id)
    if token is None or token.scope != "messages":
        raise _unprocessable("Pick a Messages access token.")
    if token_service.token_status(token) != "active":
        raise _unprocessable("That access token is expired or revoked. Pick an active Messages token.")
    if not conversations:
        raise _unprocessable("Select at least one conversation.")
    if len(conversations) > MAX_CONVERSATIONS:
        raise _unprocessable(f"At most {MAX_CONVERSATIONS} conversations per grant.")
    seen: set[str] = set()
    stored: list[dict] = []
    for item in conversations:
        mid = str(item.get("mid") or "").strip()
        psid = str(item.get("psid") or "").strip()
        page_id = item.get("page_id")
        if not mid or not psid or not page_id:
            raise _unprocessable("Each conversation needs page_id, psid and mid.")
        if mid in seen:
            continue
        seen.add(mid)
        page = page_service.get_page(db, to_uuid(page_id)) if to_uuid(page_id) else None
        if page is None:
            raise _unprocessable("Page not found.")
        if not conversation_log_service.get_conversation(page_key(page), psid, mid):
            raise _unprocessable(f"Conversation …{mid[-8:]} is not in the message log "
                                 "(older than yesterday, or message logging was off).")
        stored.append({"page_id": str(page.id), "psid": psid, "mid": mid})
    raw = GRANT_PREFIX + secrets.token_urlsafe(32)
    grant = ops_repo.add_grant(db, models.OpsConversationGrant(
        label=(label or "").strip() or None,
        token_hash=_hash(raw),
        token_prefix=raw[:len(GRANT_PREFIX) + 6],
        conversations=stored,
        token_id=token.id,
    ))
    return grant, raw


def authenticate(db: Session, raw: str, ip: str | None,
                 token: models.OpsToken) -> models.OpsConversationGrant | None:
    """The grant, if it is active and belongs to THIS access token (so an old grant
    can never be reused through another token); last use recorded; else None."""
    if not looks_like_grant(raw):
        return None
    grant = ops_repo.get_grant_by_hash(db, _hash(raw))
    if grant is None or grant.token_id != token.id or grant_status(db, grant) != "active":
        return None
    grant.last_used_at = datetime.utcnow()
    grant.last_used_ip = ip
    ops_repo.save(db, grant)
    return grant


def _get_or_404(db: Session, grant_id: uuid.UUID) -> models.OpsConversationGrant:
    grant = ops_repo.get_grant(db, grant_id)
    if grant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Grant not found.")
    return grant


def revoke(db: Session, grant_id: uuid.UUID) -> models.OpsConversationGrant:
    grant = _get_or_404(db, grant_id)
    if grant.revoked_at is None:
        grant.revoked_at = datetime.utcnow()
        ops_repo.save(db, grant)
    return grant


def delete(db: Session, grant_id: uuid.UUID) -> None:
    ops_repo.delete_grant(db, _get_or_404(db, grant_id))


def list_all(db: Session) -> list[models.OpsConversationGrant]:
    return ops_repo.list_grants(db)


def prune(db: Session) -> int:
    return ops_repo.prune_grants(db, datetime.utcnow() - timedelta(days=7))


def find_conversation(grant: models.OpsConversationGrant, mid: str) -> dict | None:
    for item in grant.conversations or []:
        if item.get("mid") == mid:
            return item
    return None
