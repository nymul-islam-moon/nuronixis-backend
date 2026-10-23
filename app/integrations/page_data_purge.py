"""Remove one page's data from Redis and from this process's caches.

Used when a page is deleted (or its data is hard-wiped). Every key the app
keeps for a page carries the page's uuid (search cache, carts, order lookups,
subscription snapshot, conversation locks, top-selling, job progress, ...) or,
for the webhook frequency counters, the Meta page id.
"""
from __future__ import annotations

import logging
import uuid

import redis

from app.core import cache
from app.core.settings import settings
from app.integrations import search_cache_store

logger = logging.getLogger(__name__)

_client: redis.Redis | None = None


def _redis() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True,
                                       socket_timeout=3, socket_connect_timeout=3)
    return _client


def _delete_matching(pattern: str) -> int:
    r = _redis()
    n = 0
    batch: list[str] = []
    for key in r.scan_iter(match=pattern, count=500):
        batch.append(key)
        if len(batch) >= 500:
            n += r.delete(*batch)
            batch = []
    if batch:
        n += r.delete(*batch)
    return n


def purge(page_id: uuid.UUID, meta_page_id: str | None) -> dict:
    """Delete the page's Redis keys and clear this process's caches. Never
    raises: a Redis outage is reported in the result, not thrown."""
    result = {"redis_keys": 0, "redis_error": None}
    pid = str(page_id)
    cache.clear_page_cache(pid)                       # in-process embedding cache
    try:
        search_cache_store.invalidate_page(pid)
        result["redis_keys"] += _delete_matching(f"nuronixis:*{pid}*")
        if meta_page_id:
            result["redis_keys"] += _delete_matching(f"webhook:freq:{meta_page_id}:*")
    except Exception as exc:  # noqa: BLE001
        logger.warning("[PAGE PURGE] redis cleanup failed for %s: %s", pid, exc)
        result["redis_error"] = type(exc).__name__
    return result
