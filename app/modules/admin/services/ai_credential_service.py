"""Super admin: the OpenAI keys stored in the system (instead of .env).

Rules: keys are encrypted and never returned (only the last 4 characters); a key becomes active only after a
passing check; only one key is active; the active key cannot be deleted.
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy.orm import Session

from app import models
from app.core import secret_box
from app.core.http_errors import bad_request
from app.integrations import ai_key_store, openai_probe
from app.integrations.openai_probe import AiStatus
from app.modules.admin.repositories import ai_credential_repo as repo

PROVIDER = "openai"      # the only provider the code supports today
_MIN_KEY = 20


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


def _get(db: Session, credential_id: uuid.UUID) -> models.AiCredential:
    row = repo.get(db, credential_id)
    if row is None:
        raise bad_request("This key does not exist.", 404)
    return row


def _apply_check(row: models.AiCredential, status: str, detail: str) -> None:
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


def import_legacy_key(db: Session, api_key: str) -> bool:
    """One-time move of the old .env key into the table as the active key. Only when the table is empty."""
    key = (api_key or "").strip()
    if not key or repo.count(db) > 0:
        return False
    if not secret_box.encryption_available():
        return False
    repo.add(db, models.AiCredential(provider=PROVIDER, label="Imported from .env", api_key=key,
                                     key_hint=key[-4:], is_active=True, status=AiStatus.UNKNOWN,
                                     status_detail="Imported from the old setting. Press Check."))
    db.commit()
    return True


def list_keys(db: Session) -> list[dict]:
    return [serialize(c) for c in repo.list_all(db)]


def create(db: Session, label: str, api_key: str) -> dict:
    label, key = _clean_label(label), _clean_key(api_key)
    _need_encryption()
    row = models.AiCredential(provider=PROVIDER, label=label, api_key=key, key_hint=key[-4:], is_active=False)
    _apply_check(row, *openai_probe.probe(key))
    repo.add(db, row)
    db.commit()
    return serialize(row)


def update(db: Session, credential_id: uuid.UUID, label: str | None, api_key: str | None) -> dict:
    row = _get(db, credential_id)
    if label is not None:
        row.label = _clean_label(label)
    if api_key:
        key = _clean_key(api_key)
        _need_encryption()
        row.api_key, row.key_hint = key, key[-4:]
        _apply_check(row, *openai_probe.probe(key))
    db.commit()
    if row.is_active:
        ai_key_store.bump()
    return serialize(row)


def check(db: Session, credential_id: uuid.UUID) -> dict:
    row = _get(db, credential_id)
    _apply_check(row, *openai_probe.probe(row.api_key))
    db.commit()
    return serialize(row)


def activate(db: Session, credential_id: uuid.UUID) -> dict:
    """Make this key the only active one — but only if it works right now."""
    row = _get(db, credential_id)
    status, detail = openai_probe.probe(row.api_key)
    _apply_check(row, status, detail)
    if status != AiStatus.WORKING:
        db.commit()
        raise bad_request(f"This key was not activated. {detail}", 400)
    repo.clear_active(db)
    row.is_active = True
    db.commit()
    ai_key_store.bump()
    return serialize(row)


def delete(db: Session, credential_id: uuid.UUID) -> None:
    row = _get(db, credential_id)
    if row.is_active:
        raise bad_request("This key is active. Activate another key first, then delete this one.", 409)
    repo.delete(db, row)
    db.commit()
