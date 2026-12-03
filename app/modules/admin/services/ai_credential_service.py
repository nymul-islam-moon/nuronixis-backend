"""Super admin: the OpenAI keys stored in the system (instead of .env).

Rules: keys are encrypted and never returned (only the last 4 characters); at most one key is active, and the super
admin may turn every key off (the bot then answers without AI); the active key cannot be deleted. OpenAI is contacted only by the Check button (ai_health_service.check); saving or activating a key
never calls it. Live messages keep the active key's status current on their own (integrations/ai_health).
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy.orm import Session

from app import models
from app.core import secret_box
from app.core.http_errors import bad_request
from app.integrations import ai_key_store
from app.integrations.openai_probe import AiStatus
from app.modules.admin.repositories import ai_credential_repo as repo
from app.modules.admin.repositories.notification_repo import ADMIN
from app.modules.admin.services import notification_service

PROVIDER = "openai"      # the only provider the code supports today
_MIN_KEY = 20
NOT_CHECKED = "Not checked yet. Press Check to test this key."


def serialize(c: models.AiCredential) -> dict:
    def iso(d):
        return d.isoformat() + "Z" if d else None
    return {"id": str(c.id), "provider": c.provider, "label": c.label, "key_hint": c.key_hint,
            "is_active": bool(c.is_active), "status": c.status, "status_detail": c.status_detail,
            "last_checked_at": iso(c.last_checked_at), "last_ok_at": iso(c.last_ok_at),
            "last_error_at": iso(c.last_error_at), "created_at": iso(c.created_at)}


def _clean_label(label: str | None) -> str:
    label = (label or "").strip()
    if not label:
        raise bad_request("Enter a name for this key.")
    return label[:80]


def _clean_key(api_key: str | None) -> str:
    key = (api_key or "").strip()
    if len(key) < _MIN_KEY or any(ch.isspace() for ch in key):
        raise bad_request("Enter the full OpenAI API key (no spaces).")
    return key


def _need_encryption() -> None:
    if not secret_box.encryption_available():
        raise bad_request("Keys cannot be stored yet: META_CREDENTIALS_KEY is not set on the server.", 503)


def get_or_404(db: Session, credential_id: uuid.UUID) -> models.AiCredential:
    row = repo.get(db, credential_id)
    if row is None:
        raise bad_request("This key does not exist.", 404)
    return row


def apply_check(row: models.AiCredential, status: str, detail: str) -> None:
    now = datetime.utcnow()
    row.status, row.status_detail, row.last_checked_at = status, detail, now
    if status == AiStatus.WORKING:
        row.last_ok_at = now
    elif status != AiStatus.RATE_LIMITED:
        row.last_error_at = now


def active_key(db: Session) -> str | None:
    """The decrypted key the system uses right now (None when no key is active)."""
    row = repo.get_active(db)
    return row.api_key if row else None


def list_keys_page(db: Session, params) -> tuple[list[dict], int]:
    """One page of keys (the key value is never included) and the total."""
    rows, total = repo.list_page(db, params)
    return [serialize(c) for c in rows], total


def create(db: Session, label: str, api_key: str) -> dict:
    label, key = _clean_label(label), _clean_key(api_key)
    _need_encryption()
    row = models.AiCredential(provider=PROVIDER, label=label, api_key=key, key_hint=key[-4:], is_active=False,
                              status=AiStatus.UNKNOWN, status_detail=NOT_CHECKED)
    repo.add(db, row)
    db.commit()
    return serialize(row)


def update(db: Session, credential_id: uuid.UUID, label: str | None, api_key: str | None) -> dict:
    row = get_or_404(db, credential_id)
    if label is not None:
        row.label = _clean_label(label)
    if api_key:
        key = _clean_key(api_key)
        _need_encryption()
        row.api_key, row.key_hint = key, key[-4:]
        row.status, row.status_detail = AiStatus.UNKNOWN, NOT_CHECKED     # a new key value: the old result no longer holds
    db.commit()
    if row.is_active:
        ai_key_store.bump()
    return serialize(row)


def activate(db: Session, credential_id: uuid.UUID) -> dict:
    """Make this key the only active one. No check here: press Check, or live messages will show whether it works."""
    row = get_or_404(db, credential_id)
    repo.clear_active(db)
    row.is_active = True
    db.commit()
    ai_key_store.bump()
    # The open "AI API down" alarm was about the previous key; this key gets its own once it fails.
    notification_service.resolve(db, ADMIN, "ai:down", f"Another key was activated: {row.label}")
    return serialize(row)


def deactivate(db: Session, credential_id: uuid.UUID) -> dict:
    """Turn this key off. With no active key the system uses no AI: the bot falls back to its replies without AI."""
    row = get_or_404(db, credential_id)
    if row.is_active:
        row.is_active = False
        db.commit()
        ai_key_store.bump()
        notification_service.resolve(db, ADMIN, "ai:down", f"The AI key was turned off: {row.label}")
    return serialize(row)


def delete(db: Session, credential_id: uuid.UUID) -> None:
    row = get_or_404(db, credential_id)
    if row.is_active:
        raise bad_request("This key is on. Turn it off first, then delete it.", 409)
    repo.delete(db, row)
    db.commit()
