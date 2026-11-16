"""AI API health: what the dashboard shows, the grouped error list, and the scheduled check.

State shown to the super admin:
  not_configured  no key is active
  unknown         the active key was never checked
  ok              the active key works
  warning         temporary trouble (rate limit, OpenAI down)
  down            the key is rejected or out of credit — the bot cannot answer with AI
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app import models
from app.integrations import openai_probe
from app.integrations.openai_probe import AiStatus
from app.modules.admin.repositories import ai_credential_repo, ai_error_repo
from app.modules.admin.services import ai_credential_service

RETENTION_DAYS = 14
_WINDOW = timedelta(hours=1)
_STATE = {AiStatus.WORKING: "ok", AiStatus.UNKNOWN: "unknown", AiStatus.INVALID_KEY: "down",
          AiStatus.NO_CREDIT: "down", AiStatus.RATE_LIMITED: "warning", AiStatus.PROVIDER_DOWN: "warning",
          AiStatus.OTHER: "warning"}


def _iso(d):
    return d.isoformat() + "Z" if d else None


def _note_error(db: Session, row: models.AiCredential | None, kind: str, http_status: int | None, n: int) -> None:
    now = datetime.utcnow()
    fp = f"{row.id if row else 'none'}:{kind}"
    err = ai_error_repo.get_by_fingerprint(db, fp)
    if err is None:
        ai_error_repo.add(db, models.AiApiError(
            fingerprint=fp, credential_id=row.id if row else None, key_label=row.label if row else None,
            kind=kind, http_status=http_status, message=openai_probe.detail_for(kind), count=n,
            first_seen=now, last_seen=now))
    else:
        err.count, err.last_seen = (err.count or 0) + n, now
        if http_status:
            err.http_status = http_status


def record_error(db: Session, kind: str, http_status: int | None = None, n: int = 1) -> None:
    """Called when a real call to OpenAI failed. Marks the active key and adds to the error list."""
    row = ai_credential_repo.get_active(db)
    if row is not None:
        now = datetime.utcnow()
        row.status, row.status_detail, row.last_error_at = kind, openai_probe.detail_for(kind), now
    _note_error(db, row, kind, http_status, n)
    db.commit()


def record_success(db: Session) -> None:
    """Called (rarely) after a call that worked. Clears the alarm on the active key."""
    row = ai_credential_repo.get_active(db)
    if row is None:
        return
    now = datetime.utcnow()
    row.last_ok_at = now
    if row.status != AiStatus.WORKING:
        row.status, row.status_detail, row.last_checked_at = AiStatus.WORKING, openai_probe.detail_for(AiStatus.WORKING), now
    db.commit()


def summary(db: Session) -> dict:
    row = ai_credential_repo.get_active(db)
    since = datetime.utcnow() - _WINDOW
    failed = ai_error_repo.count_since(db, since)
    if row is None:
        return {"state": "not_configured", "status": None, "label": None, "key_hint": None,
                "message": "No AI API key is active. The bot cannot use AI until a key is activated.",
                "since": None, "last_checked_at": None, "last_ok_at": None, "failed_last_hour": failed}
    state = _STATE.get(row.status, "warning")
    return {"state": state, "status": row.status, "label": row.label, "key_hint": row.key_hint,
            "message": row.status_detail or "", "since": _iso(row.last_error_at) if state in ("down", "warning") else None,
            "last_checked_at": _iso(row.last_checked_at), "last_ok_at": _iso(row.last_ok_at),
            "failed_last_hour": failed}


def list_errors(db: Session, limit: int = 50) -> list[dict]:
    return [{"id": str(e.id), "kind": e.kind, "key_label": e.key_label, "http_status": e.http_status,
             "message": e.message, "count": e.count, "first_seen": _iso(e.first_seen),
             "last_seen": _iso(e.last_seen)} for e in ai_error_repo.list_recent(db, max(1, min(limit, 200)))]


def clear_errors(db: Session) -> int:
    n = ai_error_repo.clear(db)
    db.commit()
    return n


def run_scheduled_check(db: Session) -> str | None:
    """Probe the active key (one tiny request), store the result, drop old errors. Returns the status."""
    ai_error_repo.prune_before(db, datetime.utcnow() - timedelta(days=RETENTION_DAYS))
    row = ai_credential_repo.get_active(db)
    if row is None:
        db.commit()
        return None
    status, detail = openai_probe.probe(row.api_key)
    ai_credential_service.apply_check(row, status, detail)
    if status not in (AiStatus.WORKING, AiStatus.UNKNOWN):
        _note_error(db, row, status, None, 1)
    db.commit()
    return status
