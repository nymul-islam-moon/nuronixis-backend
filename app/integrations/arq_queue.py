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

from arq import Retry, create_pool, func  # noqa: F401 — Retry/func re-exported for workers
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
    Settings dashboard (free = total_workers - busy) and the per-page
    worker panel's system-wide context. SCAN-based (not KEYS) so this is
    safe to call from a request handler even if the key count is large."""
    pool = await get_arq_pool()
    count = 0
    async for _ in pool.scan_iter(match=f"{_IN_PROGRESS_PREFIX}*", count=200):
        count += 1
    return count


# ── Per-page busy counter (Phase 5 — per-page worker panel) ────────────────
# ARQ's own in-progress keys (above) tell us HOW MANY jobs are running, but
# not WHICH page each one belongs to — that would require deserializing
# every in-progress job's stored args (arq:job:{id}) on every dashboard
# poll, which is slower and more fragile than just counting ourselves.
# Instead, each task function increments this counter right after it
# resolves which page it's working on, and decrements in a finally block —
# a plain Redis INCR/DECR, always kept in sync with real task execution
# because the task itself owns both sides of the counter's lifetime.
_PAGE_BUSY_PREFIX = "nuronixis:page-busy:"
_PAGE_BUSY_TTL_SECONDS = 60 * 60 * 3  # safety net: self-heals if a decrement is ever missed (crash, etc.)


async def mark_page_busy(redis, page_id: str) -> None:
    """Call once a task has resolved which page it's working on (may not be
    known at task start for enrichment tasks, which look it up from the
    product row). `redis` is ctx['redis'] from inside a task, or the
    enqueue-side pool from get_arq_pool() when called from the API side."""
    if not page_id:
        return
    key = f"{_PAGE_BUSY_PREFIX}{page_id}"
    await redis.incr(key)
    await redis.expire(key, _PAGE_BUSY_TTL_SECONDS)


async def mark_page_idle(redis, page_id: str) -> None:
    """Pair for mark_page_busy — call in a finally block so it always runs,
    success or failure. Floors at 0 (never goes negative even if paired
    calls somehow raced or one was missed)."""
    if not page_id:
        return
    key = f"{_PAGE_BUSY_PREFIX}{page_id}"
    new_val = await redis.decr(key)
    if new_val < 0:
        await redis.set(key, 0)


async def count_busy_workers_for_page(page_id: str) -> int:
    """Live count of workers currently processing a job for this specific
    page. Used by the Page Details worker panel."""
    if not page_id:
        return 0
    pool = await get_arq_pool()
    raw = await pool.get(f"{_PAGE_BUSY_PREFIX}{page_id}")
    if raw is None:
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


# ── Weighted-fair enqueue (worker-allocation redesign, messages only) ──────
#
# ARQ picks jobs off "arq:queue" (a Redis sorted set) in ASCENDING score
# order every poll — score defaults to enqueue time in ms
# (arq/connections.py::enqueue_job), so plain FIFO is what happens with no
# intervention. ARQ has no native per-tenant weighting.
#
# This does NOT predict or reserve anything. It looks at the queue depth
# RIGHT NOW, at the moment this one job is enqueued:
#   - Room not contended (queue shallower than the worker room) -> zero
#     delay, byte-for-byte the same behavior as before this feature existed.
#   - Room contended (more jobs already waiting than the room can run at
#     once) -> a small delay, inversely proportional to this page's plan
#     weight, pushed onto the job's OWN score via ARQ's native _defer_until.
#     A higher-weight page's job gets less delay -> a lower score -> ARQ's
#     own ascending-score poll naturally tends to run it first once a
#     worker frees up. Nothing about ARQ itself changes; this only nudges
#     the timestamp already used to build the score it was going to use.
#
# This is a same-moment snapshot, not a live recomputation — a job's delay
# is fixed once enqueued, matching the "score-based delay at enqueue, not a
# continuously-running custom dispatcher" design decision. It only ever
# fires under real contention, so it is a pure no-op the rest of the time.
DEFAULT_QUEUE_NAME = "arq:queue"
_CONTENTION_BASE_DELAY_MS = 400  # weight=1 job's delay when the room is fully contended


async def queue_depth() -> int:
    """How many jobs are sitting in the default queue right now (waiting,
    not yet picked up) — the contention signal for weighted enqueue."""
    pool = await get_arq_pool()
    return int(await pool.zcard(DEFAULT_QUEUE_NAME))


async def enqueue_weighted(function: str, *args, worker_weight: int = 1, **kwargs):
    """Same contract as pool.enqueue_job, plus worker_weight — the calling
    page's plan tier weight. Delay is applied only when the room is
    genuinely contended (queue_depth >= total_workers); otherwise this is
    identical to a plain enqueue_job call.

    Caller passes worker_weight=1 (the default) for any job that shouldn't
    be weighted — a plain no-op, same as calling enqueue_job directly."""
    from app.core.settings import settings

    pool = await get_arq_pool()
    weight = max(1, worker_weight)

    delay_ms = 0
    room = settings.total_workers
    if room > 0:
        depth = await queue_depth()
        if depth >= room:
            delay_ms = int(_CONTENTION_BASE_DELAY_MS / weight)

    if delay_ms > 0:
        from datetime import timedelta
        return await pool.enqueue_job(function, *args, _defer_by=timedelta(milliseconds=delay_ms), **kwargs)
    return await pool.enqueue_job(function, *args, **kwargs)


# ── Per-conversation lock (S3) ──────────────────────────────────────────────
# One customer's messages must be handled one at a time: cart, recent turns
# and last search results are read and rewritten as a whole. A short-lived
# Redis lock per (page, psid) serialises them across all worker slots and
# containers. The token makes release safe: only the holder can delete it.
_CONV_LOCK_PREFIX = "nuronixis:conv-lock:"
_RELEASE_IF_OWNER = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


async def acquire_conversation_lock(redis, page_id: str, psid: str, ttl_ms: int = 60_000) -> str | None:
    """Return a token if the lock was taken, None if another job holds it.
    The TTL frees the lock even if a worker dies mid-message."""
    import uuid as _uuid
    token = _uuid.uuid4().hex
    ok = await redis.set(f"{_CONV_LOCK_PREFIX}{page_id}:{psid}", token, nx=True, px=ttl_ms)
    return token if ok else None


async def release_conversation_lock(redis, page_id: str, psid: str, token: str) -> None:
    await redis.eval(_RELEASE_IF_OWNER, 1, f"{_CONV_LOCK_PREFIX}{page_id}:{psid}", token)

