"""The active OpenAI key, read from the database instead of .env.

Each process keeps the key in memory for CACHE_SECONDS. Saving, activating or replacing a key bumps a version
number in Redis; every process looks at that number at most every VERSION_POLL_SECONDS, so a change reaches the
backend and the worker within seconds and needs no restart.
"""
from __future__ import annotations

import logging
import threading
import time

import redis

from app.core.settings import settings

logger = logging.getLogger(__name__)

CACHE_SECONDS = 30.0
VERSION_POLL_SECONDS = 2.0
_VERSION_KEY = "ai:key:version"

_lock = threading.Lock()
_key: str | None = None
_loaded_at = 0.0
_loaded_version: str | None = None
_polled_at = 0.0
_redis: redis.Redis | None = None


def _r() -> redis.Redis:
    global _redis
    if _redis is None:
        _redis = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True, socket_timeout=1.0)
    return _redis


def _remote_version() -> str | None:
    try:
        return _r().get(_VERSION_KEY)
    except Exception as exc:  # noqa: BLE001 — Redis trouble must never stop an AI call
        logger.warning("[AI-KEY] version read failed: %s", type(exc).__name__)
        return _loaded_version


def bump() -> None:
    """Tell every process the active key changed (and drop this process's copy)."""
    global _loaded_at
    try:
        _r().set(_VERSION_KEY, str(time.time_ns()))
    except Exception as exc:  # noqa: BLE001 — the 30 s cache expiry still applies
        logger.warning("[AI-KEY] version bump failed: %s", type(exc).__name__)
    with _lock:
        _loaded_at = 0.0


def _load_from_db() -> str | None:
    from app.core.database import SessionLocal
    from app.modules.admin.services import ai_credential_service

    db = SessionLocal()
    try:
        return ai_credential_service.active_key(db)
    except Exception as exc:  # noqa: BLE001 — a wrong encryption key or a DB blip means "no key", not a crash
        logger.error("[AI-KEY] could not read the active key: %s", type(exc).__name__)
        return None
    finally:
        db.close()


def get_active_key() -> str | None:
    global _key, _loaded_at, _loaded_version, _polled_at
    now = time.monotonic()
    with _lock:
        stale = (now - _loaded_at) >= CACHE_SECONDS
        if not stale and (now - _polled_at) >= VERSION_POLL_SECONDS:
            _polled_at = now
            stale = _remote_version() != _loaded_version
        if not stale:
            return _key
    key = _load_from_db()
    version = _remote_version()
    with _lock:
        _key, _loaded_at, _loaded_version, _polled_at = key, time.monotonic(), version, time.monotonic()
    return key


def clear_cache() -> None:
    """Forget the cached key (tests, and the moment after a key is saved in this process)."""
    global _key, _loaded_at, _loaded_version, _polled_at
    with _lock:
        _key, _loaded_at, _loaded_version, _polled_at = None, 0.0, None, 0.0
