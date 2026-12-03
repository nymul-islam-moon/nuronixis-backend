"""Per-page cache for resolved product-search results.

S2b — stored in Redis (app.integrations.search_cache_store) so the API
process, where product edits invalidate it, and the ARQ worker, where the
bot searches, share one cache. Invalidation bumps a per-page version.

The in-process LRU below is only a fallback for when Redis is unreachable,
so search keeps working (at worst with the old per-process staleness).

TTL and cap sizes live in `app.core.settings` so ops can tune without a code
change.
"""
from __future__ import annotations

import logging
import time
from collections import OrderedDict
from threading import Lock
from typing import Any

from app.core import list_cache
from app.core.settings import settings
from app.integrations import search_cache_store as _store

logger = logging.getLogger(__name__)

_lock = Lock()
# _pages is an LRU over pages so a rarely-used shop can't hold a slot
# forever. Inside each page, _pages[page_id] is another LRU keyed by
# `build_key(...)` — TTL is per-entry (monotonic seconds).
_pages: "OrderedDict[str, OrderedDict[str, tuple[float, Any]]]" = OrderedDict()


def build_key(query: str, category: str | None, min_price, max_price, attributes: dict | None = None, vertical_hint: str | None = None) -> str:
    """Cache key uses the raw query (downcased) plus filters that change SQL.

    Rewritten/normalized forms are NOT included — those are stochastic outputs
    of the query analyzer and don't survive across requests reliably. The raw
    downcased query keeps the key stable across identical inbound messages.
    Attributes (Phase 2) get a stable JSON serialization so identical filter
    sets hit the same cache slot regardless of key iteration order.
    """
    import json as _json
    attr_key = ""
    if attributes:
        attr_key = _json.dumps(
            {k: sorted(v) if isinstance(v, list) else v for k, v in sorted(attributes.items()) if v},
            ensure_ascii=False,
            sort_keys=True,
        )
    return "|".join([
        (query or "").strip().lower(),
        (category or "").strip().lower(),
        "" if min_price is None else str(min_price),
        "" if max_price is None else str(max_price),
        attr_key,
        (vertical_hint or "").strip().lower(),
    ])


def _page_cache(page_id: str) -> OrderedDict:
    """Return the per-page OrderedDict, creating it under the outer LRU cap."""
    cache = _pages.get(page_id)
    if cache is None:
        if len(_pages) >= settings.SEARCH_CACHE_PAGES:
            _pages.popitem(last=False)
        cache = OrderedDict()
        _pages[page_id] = cache
    _pages.move_to_end(page_id)
    return cache


def _local_get(page_id: str, key: str) -> Any | None:
    with _lock:
        cache = _pages.get(page_id)
        if cache is None:
            return None
        entry = cache.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if time.monotonic() > expires_at:
            cache.pop(key, None)
            return None
        cache.move_to_end(key)
        _pages.move_to_end(page_id)
        return value


def _local_set(page_id: str, key: str, value: Any) -> None:
    with _lock:
        cache = _page_cache(page_id)
        cache[key] = (time.monotonic() + settings.SEARCH_CACHE_TTL_SECONDS, value)
        cache.move_to_end(key)
        while len(cache) > settings.SEARCH_CACHE_PER_PAGE:
            cache.popitem(last=False)


def get(page_id: str, key: str) -> Any | None:
    try:
        return _store.get(page_id, key)
    except Exception as exc:  # noqa: BLE001 — Redis down: degrade, don't fail search
        logger.warning("[SEARCH CACHE] redis get failed, using local cache: %s", exc)
        return _local_get(page_id, key)


def set(page_id: str, key: str, value: Any) -> None:  # noqa: A001 — mirroring dict API
    try:
        _store.set(page_id, key, value)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SEARCH CACHE] redis set failed, using local cache: %s", exc)
        _local_set(page_id, key, value)


def invalidate_page(page_id: str) -> None:
    """Drop the entire cache for a page. Call on product approve / reject /
    price update / stock update — anything that could shift a customer-facing
    result. Takes effect in every process (Redis version bump)."""
    with _lock:
        _pages.pop(page_id, None)
    list_cache.bump(str(page_id))      # the shop's cached list views go stale with the products
    try:
        _store.invalidate_page(page_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SEARCH CACHE] redis invalidate failed for %s: %s", page_id, exc)


def clear_all() -> None:
    with _lock:
        _pages.clear()
    try:
        _store.clear_all()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SEARCH CACHE] redis clear_all failed: %s", exc)
