"""Redis cache for the fields the LLM gate needs from PageAccount.

Every inbound Messenger event calls the gate, which used to hit Postgres for
`PageAccount.get_by_page_id`. That's cheap but chatty. Caching the tiny
(state, expiry, messages_remaining) tuple keyed by page_id shifts the hot
path to Redis GET — 100x+ faster and lets us drop the daily lifecycle sweep
in favour of on-demand transitions.

Cache is written by `get_snapshot()` on miss, invalidated by
`invalidate(page_id)` whenever anything mutates the underlying row
(subscription assignment, message-balance decrement, runtime grace flip).
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime
from typing import Optional

import redis

from app.core.database import SessionLocal
from app.core.settings import get_settings
from app.modules.billing.repositories import page_account_repo

logger = logging.getLogger(__name__)

_TTL_SECONDS = 300  # 5-minute safety net; explicit invalidate handles the common case
_KEY_PREFIX = "cuebee:sub_gate:v1:"

_client: redis.Redis | None = None


def _redis() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(get_settings().REDIS_URL, decode_responses=True)
    return _client


def _key(page_id: uuid.UUID) -> str:
    return f"{_KEY_PREFIX}{page_id}"


def get_snapshot(page_id: uuid.UUID) -> Optional[dict]:
    """Return {subscription_state, server_paid_until (iso), messages_remaining}
    or None if the page has no PageAccount row. Cache-first."""
    key = _key(page_id)
    try:
        cached = _redis().get(key)
    except Exception as exc:  # noqa: BLE001 — network hiccup, fall through to DB
        logger.warning("[SUB CACHE] redis GET failed for %s: %s", page_id, exc)
        cached = None

    if cached is not None:
        try:
            return json.loads(cached)
        except json.JSONDecodeError:
            pass  # cache poisoned — refetch

    # Miss (or corrupt) — read DB and refill.
    db = SessionLocal()
    try:
        row = page_account_repo.get_by_page_id(db, page_id)
    finally:
        db.close()

    if row is None:
        # No PageAccount row on this page — don't cache a marker. Page never
        # gets traffic anyway (bot silent), and if admin assigns a plan
        # later, the assign path already invalidates. Keep Redis clean.
        _safe_delete(key)
        return None

    snapshot = {
        "subscription_state": row.subscription_state,
        "server_paid_until": row.server_paid_until.isoformat() if row.server_paid_until else None,
        "messages_remaining": row.messages_remaining,
    }
    _safe_setex(key, json.dumps(snapshot))
    return snapshot


def _safe_setex(key: str, value: str) -> None:
    try:
        _redis().setex(key, _TTL_SECONDS, value)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SUB CACHE] redis SETEX failed for %s: %s", key, exc)


def _safe_delete(key: str) -> None:
    try:
        _redis().delete(key)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SUB CACHE] redis DEL failed for %s: %s", key, exc)


def invalidate(page_id: uuid.UUID) -> None:
    """Drop the cached snapshot. Call from any write path that changes
    subscription_state, server_paid_until, or messages_remaining."""
    try:
        _redis().delete(_key(page_id))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SUB CACHE] redis DEL failed for %s: %s", page_id, exc)


def parse_expiry(snapshot: dict) -> Optional[datetime]:
    """Helper for the gate: turn the cached ISO timestamp back into a datetime."""
    raw = snapshot.get("server_paid_until")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None
