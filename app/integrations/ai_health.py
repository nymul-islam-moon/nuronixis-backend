"""Watches every real OpenAI call and reports trouble to the AI API health service.

Called from the shared HTTP client in openai_client. Definite problems (rejected key, no credit) are reported at
once; temporary ones (rate limit, OpenAI down) only after 3 in a row. A success is reported at most once a
minute. Reporting never raises and never slows a call by more than one short database write.
"""
from __future__ import annotations

import logging
import threading
import time

from app.integrations.openai_probe import AiStatus, classify_http

logger = logging.getLogger(__name__)

TRANSIENT_STREAK = 3
SUCCESS_EVERY_SECONDS = 60.0
REPORT_EVERY_SECONDS = 10.0       # same kind reported at most this often; extra failures are added to the count

_lock = threading.Lock()
_streak = 0
_last_success_at = float("-inf")      # monotonic() can be tiny on a fresh machine: never "0 s ago"
_last_report: dict[str, float] = {}
_unflushed: dict[str, int] = {}


def _write(kind: str | None, http_status: int | None, n: int) -> None:
    from app.core.database import SessionLocal
    from app.modules.admin.services import ai_health_service

    db = SessionLocal()
    try:
        if kind is None:
            ai_health_service.record_success(db)
        else:
            ai_health_service.record_error(db, kind, http_status, n)
    except Exception as exc:  # noqa: BLE001 — health reporting must never break a customer's reply
        logger.warning("[AI-HEALTH] could not record: %s", type(exc).__name__)
    finally:
        db.close()


def _report_error(kind: str, http_status: int | None) -> None:
    now = time.monotonic()
    with _lock:
        _unflushed[kind] = _unflushed.get(kind, 0) + 1
        if now - _last_report.get(kind, float("-inf")) < REPORT_EVERY_SECONDS:
            return
        _last_report[kind] = now
        n = _unflushed.pop(kind, 1)
    _write(kind, http_status, n)


def observe_response(status_code: int, error_code: str | None = None) -> None:
    global _streak, _last_success_at
    kind = classify_http(status_code, error_code)
    if kind == AiStatus.WORKING:
        now = time.monotonic()
        with _lock:
            _streak = 0
            due = now - _last_success_at >= SUCCESS_EVERY_SECONDS
            if due:
                _last_success_at = now
        if due:
            _write(None, None, 0)
        return
    if kind == AiStatus.OTHER:        # a 4xx caused by one bad request says nothing about the key
        return
    if kind in AiStatus.DEFINITE_ERRORS:
        _report_error(kind, status_code)
        return
    with _lock:
        _streak += 1
        reached = _streak >= TRANSIENT_STREAK
    if reached:
        _report_error(kind, status_code)


def observe_transport_error() -> None:
    """The request never got an answer (connection failed or timed out)."""
    global _streak
    with _lock:
        _streak += 1
        reached = _streak >= TRANSIENT_STREAK
    if reached:
        _report_error(AiStatus.PROVIDER_DOWN, None)


def reset() -> None:
    """Tests."""
    global _streak, _last_success_at
    with _lock:
        _streak, _last_success_at = 0, float("-inf")
        _last_report.clear()
        _unflushed.clear()
