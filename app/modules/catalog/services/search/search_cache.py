"""In-process, per-page LRU cache for resolved product-search results.

Matches the existing `app.core.cache` pattern (in-process OrderedDict, single-
server design). Kept separate from `core.cache` because that module already
scopes its lifetime to per-page query-embedding vectors — a different eviction
profile than search-result dicts.

Nothing here is Redis-backed. If the platform moves to multi-worker in future,
this module is the single point to migrate: swap the OrderedDict layer for
Redis without changing callers.

TTL and cap sizes live in `app.core.settings` so ops can tune without a code
change.
"""
from __future__ import annotations

import time
from collections import OrderedDict
from threading import Lock
from typing import Any

from app.core.settings import settings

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


def get(page_id: str, key: str) -> Any | None:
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


def set(page_id: str, key: str, value: Any) -> None:  # noqa: A001 — mirroring dict API
    with _lock:
        cache = _page_cache(page_id)
        cache[key] = (time.monotonic() + settings.SEARCH_CACHE_TTL_SECONDS, value)
        cache.move_to_end(key)
        while len(cache) > settings.SEARCH_CACHE_PER_PAGE:
            cache.popitem(last=False)


def invalidate_page(page_id: str) -> None:
    """Drop the entire cache for a page. Call on product approve / reject /
    price update / stock update — anything that could shift a customer-facing
    result."""
    with _lock:
        _pages.pop(page_id, None)


def clear_all() -> None:
    with _lock:
        _pages.clear()
