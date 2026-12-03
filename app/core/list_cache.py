"""Redis cache for the first page of a default list view (plan: docs/plan/server-side-lists.md, section 4).

What is cached: page 1 of a list with no search term, plus the counts and small reference lists that come
with it. Searches and later pages go to Postgres (they are too varied to be worth caching; indexes cover them).

Key:  nuronixis:list:v1:<endpoint>:<role>:<scope>:<version>:<hash of the sort and filters>
      role and scope (a shop id, or "admin") come from the signed-in user, never from request parameters.
Invalidation: `bump(scope)` raises the scope's version, so every older entry is simply never read again and
      expires by TTL. Product writes already call `search_cache.invalidate_page`, which bumps this too.
Safety: a cache problem must never fail a request. Any Redis error answers from Postgres and the cache is
      skipped for a few seconds so a dead Redis does not slow every request down.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from typing import Any, Callable

import redis
from fastapi.encoders import jsonable_encoder

from app.core.settings import settings

logger = logging.getLogger(__name__)

_PREFIX = "nuronixis:list:v1"
_VERSION_PREFIX = "nuronixis:list:ver"
_STATS_KEY = "nuronixis:list:stats"
_DOWN_SECONDS = 15
_LOG_EVERY = 200

_client: redis.Redis | None = None
_down_until = 0.0
_lock = threading.Lock()
_hits = 0
_misses = 0


def _redis() -> redis.Redis | None:
    """The cache connection, or None while the cache is switched off or recently unreachable."""
    global _client
    if not settings.LIST_CACHE_ENABLED or time.monotonic() < _down_until:
        return None
    if _client is None:
        _client = redis.Redis.from_url(settings.LIST_CACHE_URL, decode_responses=True,
                                       socket_timeout=0.25, socket_connect_timeout=0.25)
    return _client


def _failed(exc: Exception) -> None:
    global _down_until
    _down_until = time.monotonic() + _DOWN_SECONDS
    logger.warning("[LIST CACHE] unavailable, answering from Postgres for %ss: %s", _DOWN_SECONDS, exc)


def cacheable(params: Any) -> bool:
    """Only the first page of a view with no search term is cached."""
    return getattr(params, "offset", 0) == 0 and not (getattr(params, "q", "") or "").strip()


def _digest(params: Any, filters: dict | None) -> str:
    shape = {"limit": params.limit, "sort": params.sort, "order": params.order, "f": filters or {}}
    return hashlib.sha1(json.dumps(shape, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _record(endpoint: str, hit: bool) -> None:
    """Hit and miss counts, shared by every worker (Redis hash) and summarised in the log."""
    global _hits, _misses
    with _lock:
        if hit:
            _hits += 1
        else:
            _misses += 1
        total = _hits + _misses
        report = total % _LOG_EVERY == 0
        hits = _hits
    try:
        r = _redis()
        if r is not None:
            r.hincrby(_STATS_KEY, f"{endpoint}:{'hit' if hit else 'miss'}", 1)
    except Exception:  # noqa: BLE001 - statistics are optional
        pass
    if report:
        logger.info("[LIST CACHE] hit rate %d%% (%d of %d lookups in this process)", round(100 * hits / total), hits, total)


def get_or_build(endpoint: str, role: str, scope: str, params: Any, build: Callable[[], Any], *,
                 filters: dict | None = None, ttl: int | None = None) -> Any:
    """The cached payload for this view, or `build()` (and store it). `build` returns plain data
    (dicts, lists, numbers, strings) or anything FastAPI can encode as JSON."""
    r = _redis()
    if r is None or not cacheable(params):
        return build()
    try:
        version = r.get(f"{_VERSION_PREFIX}:{scope}") or "0"
        key = f"{_PREFIX}:{endpoint}:{role}:{scope}:{version}:{_digest(params, filters)}"
        raw = r.get(key)
        if raw is not None:
            _record(endpoint, True)
            return json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        _failed(exc)
        return build()
    value = jsonable_encoder(build())
    _record(endpoint, False)
    try:
        r.set(key, json.dumps(value), ex=ttl or settings.LIST_CACHE_TTL_SECONDS)
    except Exception as exc:  # noqa: BLE001
        _failed(exc)
    return value


def bump(scope: str) -> None:
    """A write changed this scope's lists (a shop id, or "admin"): old entries are never read again."""
    try:
        r = _redis()
        if r is not None:
            r.incr(f"{_VERSION_PREFIX}:{scope}")
    except Exception as exc:  # noqa: BLE001
        _failed(exc)


def stats() -> dict:
    """{endpoint: {"hit": n, "miss": n, "rate": percent}} across every worker since the cache was last flushed."""
    out: dict[str, dict] = {}
    try:
        r = _redis()
        raw = r.hgetall(_STATS_KEY) if r is not None else {}
    except Exception as exc:  # noqa: BLE001
        _failed(exc)
        raw = {}
    for field, n in raw.items():
        endpoint, _, kind = field.rpartition(":")
        out.setdefault(endpoint, {"hit": 0, "miss": 0})[kind] = int(n)
    for row in out.values():
        total = row["hit"] + row["miss"]
        row["rate"] = round(100 * row["hit"] / total) if total else 0
    return out
