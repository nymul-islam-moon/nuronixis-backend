"""Redis cache for 11-digit order lookups (C1).

A customer typing an 11-digit token (order code or phone number) hits this
cache first so the same lookup doesn't touch Postgres on retries. The cached
value is the pre-formatted status summary, not the raw Order — the caller
just sends it as the reply.

Invalidation is per-psid because status transitions (approve/reject/deliver)
affect exactly one customer's view of one order at a time. `invalidate_for_psid`
is the sledgehammer path — cheap key deletion via SCAN when we don't know
which token(s) the customer used to look up this order.
"""
from __future__ import annotations

import logging
import uuid
from typing import Optional

import redis

from app.core.settings import settings

logger = logging.getLogger(__name__)

_TTL_SECONDS = 300  # 5-minute safety net
_KEY_PREFIX = "nuronixis:order_lookup:v1:"

_client: redis.Redis | None = None


def _redis() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    return _client


def _key(page_id: uuid.UUID, psid: str, token: str) -> str:
    return f"{_KEY_PREFIX}{page_id}:{psid}:{token}"


def _psid_pattern(page_id: uuid.UUID, psid: str) -> str:
    return f"{_KEY_PREFIX}{page_id}:{psid}:*"


def get(page_id: uuid.UUID, psid: str, token: str) -> Optional[str]:
    """Return the cached reply string for this token, or None on miss."""
    try:
        return _redis().get(_key(page_id, psid, token))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[ORDER LOOKUP CACHE] GET failed: %s", exc)
        return None


def set_reply(page_id: uuid.UUID, psid: str, token: str, reply: str) -> None:
    """Cache the pre-formatted reply string for this token."""
    try:
        _redis().setex(_key(page_id, psid, token), _TTL_SECONDS, reply)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[ORDER LOOKUP CACHE] SETEX failed: %s", exc)


def invalidate_for_psid(page_id: uuid.UUID, psid: str) -> None:
    """Drop every cached lookup for this (page, psid). Called on order create,
    approve, reject — any status change that would make a cached summary stale."""
    pattern = _psid_pattern(page_id, psid)
    try:
        client = _redis()
        for key in client.scan_iter(match=pattern, count=200):
            client.delete(key)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[ORDER LOOKUP CACHE] invalidate pattern=%s failed: %s", pattern, exc)
