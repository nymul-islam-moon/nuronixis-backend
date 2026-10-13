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
from datetime import datetime, timedelta

from app.core.database import SessionLocal
from app.modules.ops.repositories import ops_repo

ERROR_RETENTION_DAYS = 7
_VOLATILE = re.compile(r"0x[0-9a-f]+|[0-9a-f]{8}-[0-9a-f-]{27,}|\d+")


def fingerprint(source: str, error_type: str, location: str | None, message: str) -> str:
    # With a code location the message is left out (it often holds ids);
    # without one (frontend, plain logger.error) the message, minus numbers
    # and ids, is what identifies the error.
    key = location or _VOLATILE.sub("#", message or "")[:300]
    return hashlib.sha256(f"{source}|{error_type}|{key}".encode()).hexdigest()


def record(event: dict) -> None:
    source = event.get("source") or "backend"
    error_type = (event.get("error_type") or "Error")[:200]
    message = (event.get("message") or "")[:1000]
    location = (event.get("location") or None)
    db = SessionLocal()
    try:
        ops_repo.upsert_error(
            db, fingerprint(source, error_type, location, message),
            source=source, error_type=error_type, message=message, location=location,
            traceback=event.get("traceback"), request_id=event.get("request_id"),
        )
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
