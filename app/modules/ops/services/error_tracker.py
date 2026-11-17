"""Grouped error tracker (N50).

Registered as the log portal's error sink, so every ERROR log record (and
every `logger.exception`, including ARQ job failures) in the API and the
worker lands here, plus `error` reports from the browser. Errors are grouped
by fingerprint — source + type + code location — so one bug that fires a
thousand times is one row with count=1000.
"""
from __future__ import annotations

import hashlib
import re
import threading
import time
from datetime import datetime, timedelta

from app.core.database import SessionLocal
from app.modules.admin.services import notification_service
from app.modules.ops.repositories import ops_repo

ERROR_RETENTION_DAYS = 7
_VOLATILE = re.compile(r"0x[0-9a-f]+|[0-9a-f]{8}-[0-9a-f-]{27,}|\d+")


def fingerprint(source: str, error_type: str, location: str | None, message: str) -> str:
    # With a code location the message is left out (it often holds ids);
    # without one (frontend, plain logger.error) the message, minus numbers
    # and ids, is what identifies the error.
    key = location or _VOLATILE.sub("#", message or "")[:300]
    return hashlib.sha256(f"{source}|{error_type}|{key}".encode()).hexdigest()


# A new kind of error from the server tells the super admin (frontend reports are anyone's to send, so they only
# show in System Monitor). At most NOTICE_CAP_PER_HOUR new notices an hour, so an outage that throws many
# different errors cannot flood the bell.
NOTICE_SOURCES = ("backend", "worker")
NOTICE_CAP_PER_HOUR = 20
_cap_lock = threading.Lock()
_cap_window = [0.0, 0]          # [window start (monotonic), notices sent in it]


def _may_notify() -> bool:
    now = time.monotonic()
    with _cap_lock:
        if now - _cap_window[0] >= 3600:
            _cap_window[0], _cap_window[1] = now, 0
        if _cap_window[1] >= NOTICE_CAP_PER_HOUR:
            return False
        _cap_window[1] += 1
        return True


def _notify_new_error(db, fp: str, source: str, error_type: str, message: str, location: str | None) -> None:
    notification_service.raise_notice(
        db, notification_service.ADMIN, kind="system_error", category="system", severity="critical",
        label="New error", title=f"{source.capitalize()} · {error_type}", body=(message or "")[:300] or None,
        link="/console/system?tab=errors", dedupe_key=f"error:{fp}",
        details={"Where": location, "Source": source, "Type": error_type})


def record(event: dict) -> None:
    source = event.get("source") or "backend"
    error_type = (event.get("error_type") or "Error")[:200]
    message = (event.get("message") or "")[:1000]
    location = (event.get("location") or None)
    db = SessionLocal()
    try:
        fp = fingerprint(source, error_type, location, message)
        count = ops_repo.upsert_error(
            db, fp, source=source, error_type=error_type, message=message, location=location,
            traceback=event.get("traceback"), request_id=event.get("request_id"),
        )
        if count == 1 and source in NOTICE_SOURCES and _may_notify():
            _notify_new_error(db, fp, source, error_type, message, location)   # never raises, never logs an ERROR
    except Exception:  # noqa: BLE001 — DB down: the line is still in the log file
        db.rollback()
    finally:
        db.close()


def prune(db) -> int:
    return ops_repo.prune_errors(db, datetime.utcnow() - timedelta(days=ERROR_RETENTION_DAYS))


def to_dict(row, with_trace: bool = False) -> dict:
    out = {
        "id": str(row.id),
        "source": row.source,
        "error_type": row.error_type,
        "message": row.message,
        "location": row.location,
        "count": row.count,
        "first_seen": row.first_seen.isoformat() + "Z" if row.first_seen else None,
        "last_seen": row.last_seen.isoformat() + "Z" if row.last_seen else None,
        "last_request_id": row.last_request_id,
    }
    if with_trace:
        out["traceback"] = row.traceback
    return out
