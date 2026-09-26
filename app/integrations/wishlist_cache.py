"""Redis mirror of the pending-to-order wishlist cart (C2).

The authoritative cart lives on ConversationSession.session_context. This
cache is a write-through mirror so downstream reads (notably the wishlist-
first check inside product_search — C4) can skip the DB round-trip.

TTL matches SESSION_TIMEOUT so an idle customer's cart evicts on the same
schedule the session itself expires.
"""
from __future__ import annotations

import json
import logging
import uuid
from typing import Optional

import redis

from app.core.settings import settings

logger = logging.getLogger(__name__)

_TTL_SECONDS = 30 * 60  # matches intent.SESSION_TIMEOUT
_KEY_PREFIX = "nuronixis:wishlist:v1:"

_client: redis.Redis | None = None


def _redis() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    return _client


def _key(page_id: uuid.UUID, psid: str) -> str:
    return f"{_KEY_PREFIX}{page_id}:{psid}"


def get(page_id: uuid.UUID, psid: str) -> Optional[list[dict]]:
    """Return the cached cart list, or None on miss / cache error. None means
    "unknown — check the DB"; an empty list means "definitely empty"."""
    try:
        raw = _redis().get(_key(page_id, psid))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[WISHLIST CACHE] GET failed: %s", exc)
        return None
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, list) else None


def set_cart(page_id: uuid.UUID, psid: str, cart: list[dict]) -> None:
    """Mirror the current cart. Called after every successful _save_cart /
    _clear_cart write to the session row."""
    try:
        _redis().setex(_key(page_id, psid), _TTL_SECONDS, json.dumps(cart))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[WISHLIST CACHE] SETEX failed: %s", exc)


def invalidate(page_id: uuid.UUID, psid: str) -> None:
    """Drop the mirror. Called on order create (cart is no longer pending)."""
    try:
        _redis().delete(_key(page_id, psid))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[WISHLIST CACHE] DEL failed: %s", exc)
