"""ARQ (Redis-backed) queue wiring — S7.M1.

Owns the single Redis-connection pool the FastAPI process uses to enqueue
jobs. The ARQ worker process (see `app/worker_settings.py`) opens its own
pool via its `WorkerSettings.redis_settings`; the two never share a pool.

Public surface:
    - `get_arq_pool()` — lazy async accessor. Callers `await` it once per
       request; the pool is created on first use and reused thereafter.
    - `close_arq_pool()` — FastAPI shutdown hook.
    - `RedisSettings` (re-exported) — used by worker_settings.

Rule 3 (integrations only): every ARQ import in the app must go through
this module, not `arq` directly.
"""
from __future__ import annotations

import logging
from typing import Optional

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings

from app.core.settings import settings

logger = logging.getLogger(__name__)

_pool: Optional[ArqRedis] = None


def _parse_redis_url(url: str) -> RedisSettings:
    """arq's RedisSettings takes host/port/db/password separately; parse
    the standard `redis://[:password@]host:port/db` URL into that shape."""
    from urllib.parse import urlparse

    parsed = urlparse(url)
    return RedisSettings(
        host=parsed.hostname or "redis",
        port=parsed.port or 6379,
        database=int((parsed.path or "/0").lstrip("/") or 0),
        password=parsed.password,
    )


def get_redis_settings() -> RedisSettings:
    return _parse_redis_url(settings.REDIS_URL)


async def get_arq_pool() -> ArqRedis:
    """Return the shared enqueue-side pool, creating it on first call."""
    global _pool
    if _pool is None:
        _pool = await create_pool(get_redis_settings())
        logger.info("[ARQ] enqueue pool opened: %s", settings.REDIS_URL)
    return _pool


async def close_arq_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None
        logger.info("[ARQ] enqueue pool closed")


# ── Live pool status (Phase 5 — worker capacity dashboard) ─────────────────
# Every currently-executing ARQ job holds a Redis key "arq:in-progress:
# {job_id}" for its duration (arq/constants.py:in_progress_key_prefix,
# arq/worker.py — set right before the job runs, deleted/expired right
# after). Counting those keys is the real, live "workers busy right now"
# number — no separate bookkeeping needed, no risk of drifting from what
# ARQ itself is actually doing.
_IN_PROGRESS_PREFIX = "arq:in-progress:"


async def count_busy_workers() -> int:
    """Live count of jobs actively running right now, across every queue —
    this is what a worker slot being "busy" means. Used by the Server
    Settings dashboard (free = total_workers - busy) and, later, the
    per-page worker panel. SCAN-based (not KEYS) so this is safe to call
    from a request handler even if the key count is large."""
    pool = await get_arq_pool()
    count = 0
    async for _ in pool.scan_iter(match=f"{_IN_PROGRESS_PREFIX}*", count=200):
        count += 1
    return count
