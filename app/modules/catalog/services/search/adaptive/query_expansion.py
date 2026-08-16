"""Cached query expansion for the adaptive search path.

Query expansion (adding synonyms + Bengali/Banglish variants to a raw
query) helps semantic search find products that are worded differently
than the user typed. Naively, every search calls the LLM — at 100K
searches/day that would burn ~$20/day. Aggressive caching removes almost
all of that spend because a small vocabulary of queries dominates traffic
in practice.

Cache policy:
- Global (not per-customer): expansions are linguistic, not business-specific.
- Keyed by the normalized query text (lowercased + stripped).
- LRU eviction at CACHE_MAX_SIZE, TTL at CACHE_TTL_SECONDS.
- On expansion failure, we cache the identity result briefly so a broken
  LLM key doesn't cause a hot-loop of retries.

Entry point:
    expand_query_cached(query) -> dict   # same shape as ingest.expand_query
"""
from __future__ import annotations

import os
import time
from collections import OrderedDict
from threading import Lock
from typing import Any

CACHE_MAX_SIZE = int(os.getenv("QUERY_EXPANSION_CACHE_SIZE", "2000"))
CACHE_TTL_SECONDS = int(os.getenv("QUERY_EXPANSION_TTL_SECONDS", str(24 * 60 * 60)))

_cache: "OrderedDict[str, tuple[float, dict[str, Any]]]" = OrderedDict()
_lock = Lock()

_stats = {"hits": 0, "misses": 0, "sets": 0}


def _normalize_key(query: str) -> str:
    return (query or "").strip().lower()


def _get_from_cache(key: str) -> dict[str, Any] | None:
    with _lock:
        entry = _cache.get(key)
        if entry is None:
            return None
        ts, value = entry
        if time.time() - ts > CACHE_TTL_SECONDS:
            _cache.pop(key, None)
            return None
        _cache.move_to_end(key)
        _stats["hits"] += 1
        return value


def _set_in_cache(key: str, value: dict[str, Any]) -> None:
    with _lock:
        _cache[key] = (time.time(), value)
        _cache.move_to_end(key)
        while len(_cache) > CACHE_MAX_SIZE:
            _cache.popitem(last=False)
        _stats["sets"] += 1


def expand_query_cached(query: str) -> dict[str, Any]:
    """Return the (cached) expansion for a query. Falls back to the identity
    result on any failure so search Layer 3 never blocks on expansion."""
    key = _normalize_key(query)
    if not key:
        return {"original": query, "keywords": [], "expanded_text": query}

    cached = _get_from_cache(key)
    if cached is not None:
        return cached

    with _lock:
        _stats["misses"] += 1

    # Import lazily to avoid circulars — ingest imports the adaptive
    # services and would loop if adaptive imported ingest at module load.
    from app.modules.catalog.services import ingest

    try:
        expansion = ingest.expand_query(query)
    except Exception as exc:  # noqa: BLE001
        expansion = {"original": query, "keywords": [], "expanded_text": query, "error": str(exc)}
    _set_in_cache(key, expansion)
    return expansion


def cache_stats() -> dict[str, Any]:
    with _lock:
        total = _stats["hits"] + _stats["misses"]
        hit_rate = (_stats["hits"] / total) if total else 0.0
        return {
            "size": len(_cache),
            "max_size": CACHE_MAX_SIZE,
            "ttl_seconds": CACHE_TTL_SECONDS,
            "hits": _stats["hits"],
            "misses": _stats["misses"],
            "sets": _stats["sets"],
            "hit_rate": hit_rate,
        }


def clear_cache() -> int:
    with _lock:
        n = len(_cache)
        _cache.clear()
        _stats.update({"hits": 0, "misses": 0, "sets": 0})
        return n
