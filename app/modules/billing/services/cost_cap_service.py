"""S9.M4 — daily USD cost-cap throttle.

When today's cumulative OpenAI USD spend exceeds `settings.DAILY_OPENAI_USD_CAP`,
non-critical LLM calls (enrichment, embeddings) get blocked while critical
paths (webhook intent classify) keep flowing.

`is_capped()` opens its own short-lived DB session and caches the answer for
`COST_CAP_REFRESH_SECONDS` — the cost query hits an indexed timestamp so the
overhead is trivial, but the cache keeps a hot webhook loop from re-querying
on every message.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from app.core.database import SessionLocal
from app.core.settings import settings
from app.modules.billing.repositories import cost_log_repo


@dataclass
class _CachedCap:
    capped: bool
    total_usd: float
    checked_at: float


_cache: _CachedCap | None = None


def _refresh() -> _CachedCap:
    global _cache
    if settings.DAILY_OPENAI_USD_CAP <= 0:
        _cache = _CachedCap(capped=False, total_usd=0.0, checked_at=time.monotonic())
        return _cache
    db = SessionLocal()
    try:
        total = cost_log_repo.sum_usd_today(db)
    finally:
        db.close()
    _cache = _CachedCap(
        capped=(total >= settings.DAILY_OPENAI_USD_CAP),
        total_usd=total,
        checked_at=time.monotonic(),
    )
    return _cache


def is_capped() -> bool:
    """Return True if today's spend has hit the cap. Cached for
    COST_CAP_REFRESH_SECONDS."""
    global _cache
    if _cache is None:
        return _refresh().capped
    age = time.monotonic() - _cache.checked_at
    if age >= settings.COST_CAP_REFRESH_SECONDS:
        return _refresh().capped
    return _cache.capped


def snapshot() -> dict:
    """Diagnostic view for admin — today's total USD, cap, current cache age."""
    if _cache is None:
        _refresh()
    age = time.monotonic() - _cache.checked_at
    return {
        "total_usd_today": _cache.total_usd,
        "cap_usd": settings.DAILY_OPENAI_USD_CAP,
        "capped": _cache.capped,
        "cache_age_s": age,
        "refresh_interval_s": settings.COST_CAP_REFRESH_SECONDS,
    }
