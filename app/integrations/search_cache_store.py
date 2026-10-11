"""Redis backing store for the product-search result cache (S2b).

The bot searches inside the ARQ worker while product edits happen in the API
process, so an in-process cache could never be invalidated from where the
edits happen. This module keeps cached results in Redis, shared by every
process.

Invalidation is versioned instead of deleting keys: each page has a counter
`nuronixis:search:ver:{page_id}` that is part of every cache key. Bumping it
(INCR) makes all older entries unreachable at once; they expire on their TTL.
`clear_all` bumps a global epoch the same way.

All functions raise on Redis errors — the caller (search_cache) decides how
to degrade.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import redis

from app.core.settings import settings

_PREFIX = "nuronixis:search:"
_EPOCH_KEY = f"{_PREFIX}epoch"

_client: redis.Redis | None = None


def _redis() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(
            settings.REDIS_URL, decode_responses=True,
            socket_timeout=0.5, socket_connect_timeout=0.5,
        )
    return _client


# ── Lossless JSON for search results ───────────────────────────────────────
# Results carry Decimal prices (Numeric columns). Returning floats on a cache
# hit would change downstream arithmetic (Decimal * float raises), so types
# are tagged and restored exactly.

def _encode(obj: Any):
    if isinstance(obj, Decimal):
        return {"__dec__": str(obj)}
    if isinstance(obj, uuid.UUID):
        return {"__uuid__": str(obj)}
    if isinstance(obj, datetime):
        return {"__dt__": obj.isoformat()}
    if isinstance(obj, date):
        return {"__date__": obj.isoformat()}
    raise TypeError(f"not cacheable: {type(obj).__name__}")


def _decode(d: dict):
    if len(d) == 1:
        if "__dec__" in d:
            return Decimal(d["__dec__"])
        if "__uuid__" in d:
            return uuid.UUID(d["__uuid__"])
        if "__dt__" in d:
            return datetime.fromisoformat(d["__dt__"])
        if "__date__" in d:
            return date.fromisoformat(d["__date__"])
    return d


def _entry_key(page_id: str, key: str) -> str:
    r = _redis()
    epoch, ver = r.mget(_EPOCH_KEY, f"{_PREFIX}ver:{page_id}")
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
    return f"{_PREFIX}e{epoch or 0}:{page_id}:v{ver or 0}:{digest}"


def get(page_id: str, key: str) -> Any | None:
    raw = _redis().get(_entry_key(page_id, key))
    if raw is None:
        return None
    return json.loads(raw, object_hook=_decode)


def set(page_id: str, key: str, value: Any) -> None:  # noqa: A001 — mirrors dict API
    try:
        payload = json.dumps(value, default=_encode, ensure_ascii=False)
    except TypeError:
        return  # a value we can't round-trip exactly — just don't cache it
    _redis().set(_entry_key(page_id, key), payload, ex=settings.SEARCH_CACHE_TTL_SECONDS)


def invalidate_page(page_id: str) -> None:
    _redis().incr(f"{_PREFIX}ver:{page_id}")


def clear_all() -> None:
    _redis().incr(_EPOCH_KEY)
