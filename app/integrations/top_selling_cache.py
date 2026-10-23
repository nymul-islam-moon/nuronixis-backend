"""Redis cache for the top-selling product list per page (C3).

Payload is a list of product-id strings ordered by sold_count DESC, price
ASC. Refreshed lazily on cache miss; invalidated when a page admin
approves an order (that's when sold_count bumps).

TTL is 1 hour — small staleness is fine because the value only affects
ranking of already-live search results, not correctness.
"""
from __future__ import annotations

import json
import logging
import uuid
from typing import Optional

import redis

from app.core.settings import settings

logger = logging.getLogger(__name__)

_TTL_SECONDS = 3600
_KEY_PREFIX = "nuronixis:top_selling:v1:"

_client: redis.Redis | None = None


def _redis() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    return _client


def _key(page_id: uuid.UUID) -> str:
    return f"{_KEY_PREFIX}{page_id}"


def get(page_id: uuid.UUID) -> Optional[list[str]]:
    """Cached top-100 product ids, or None on miss."""
    try:
        raw = _redis().get(_key(page_id))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[TOP SELLING CACHE] GET failed: %s", exc)
        return None
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, list) else None


def set_ids(page_id: uuid.UUID, ids: list[str]) -> None:
    try:
        _redis().setex(_key(page_id), _TTL_SECONDS, json.dumps(ids))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[TOP SELLING CACHE] SETEX failed: %s", exc)


def invalidate(page_id: uuid.UUID) -> None:
    """Drop the cache. Called after any sold_count bump on this page."""
    try:
        _redis().delete(_key(page_id))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[TOP SELLING CACHE] DEL failed: %s", exc)
