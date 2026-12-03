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
import time
from typing import Optional

from arq import Retry, create_pool, cron, func  # noqa: F401 — re-exported for workers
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


# ── Queue depth (worker pool dashboard) ────────────────────────────────────
# One shared worker pool: every page's jobs run first-come-first-served; the
# only limit is the pool size (max_jobs from SERVER_CORES). No per-plan weight.
DEFAULT_QUEUE_NAME = "arq:queue"


async def queue_depth() -> int:
    """How many jobs are waiting in the default queue right now (not yet
    picked up). ARQ keeps a job in this sorted set until it FINISHES, so the
    raw size also counts the jobs that are running — those are subtracted."""
    pool = await get_arq_pool()
    total = int(await pool.zcard(DEFAULT_QUEUE_NAME))
    return max(0, total - await count_busy_workers())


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



# ── Worker heartbeat + Redis stats (N50 System Monitor) ────────────────────
# The worker writes a timestamp every 30 s from a background task (not a
# cron job, so it keeps beating while every job slot is busy). A missing or
# old heartbeat means the worker container is down or hung.
WORKER_HEARTBEAT_KEY = "nuronixis:worker:heartbeat"
WORKER_HEARTBEAT_INTERVAL_SECONDS = 30


MAX_JOBS_KEY = "nuronixis:worker:max_jobs"


async def write_worker_heartbeat(redis, max_jobs: int | None = None) -> None:
    await redis.set(WORKER_HEARTBEAT_KEY, str(time.time()), ex=600)
    if max_jobs is not None:
        # The worker's real size (incl. the no-.env fallback), for the live monitor.
        await redis.set(MAX_JOBS_KEY, str(int(max_jobs)), ex=600)


# ── Running-job registry (live worker monitor) ──────────────────────────────
# ARQ tells us HOW MANY jobs run (arq:in-progress:* keys) but not WHICH. The
# worker's job hooks record each job here on start and remove it on end. The
# API only trusts an entry while ARQ's own in-progress key still exists, so a
# job lost to a crash disappears by itself.
RUNNING_KEY = "nuronixis:worker:running"
_RUNNING_TTL_SECONDS = 6 * 60 * 60

JOB_LABELS = {
    "process_webhook_event_task": "Customer message reply",
    "enrich_upload_task": "Product enrichment",
    "enrich_bulk_task": "Bulk product enrichment",
    "import_csv_rows_task": "CSV product import",
    "meta_data_deletion_task": "Meta data deletion",
    "scheduler_tick_task": "Scheduled jobs",
    "run_scheduled_job_task": "Scheduled job (run now)",
    "auto_customer_cleanup_task": "Customer data cleanup",
    "auto_tester_cleanup_task": "Bot Tester cleanup",
    "auto_subscription_check_task": "Subscription check",
    "auto_stuck_products_task": "Stuck products",
    "auto_log_cleanup_task": "Log cleanup",
}
# Which positional argument names the page, and what kind of id it is.
_JOB_PAGE_ARG = {"process_webhook_event_task": ("meta", 1), "import_csv_rows_task": ("page", 1)}


async def job_started(ctx: dict) -> None:
    """ARQ on_job_start hook. Must never fail a job, so everything is swallowed."""
    try:
        import json
        from arq.jobs import Job
        redis = ctx["redis"]
        job_id = ctx["job_id"]
        info = await Job(job_id, redis).info()
        function = getattr(info, "function", None) or "unknown"
        ref = None
        arg_pos = _JOB_PAGE_ARG.get(function)
        args = getattr(info, "args", None) or ()
        if arg_pos and len(args) > arg_pos[1] and args[arg_pos[1]]:
            ref = [arg_pos[0], str(args[arg_pos[1]])]
        await redis.hset(RUNNING_KEY, job_id, json.dumps({
            "function": function, "started": time.time(), "attempt": ctx.get("job_try"), "ref": ref,
        }))
        await redis.expire(RUNNING_KEY, _RUNNING_TTL_SECONDS)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[ARQ] job_started hook skipped: %s", exc)


async def job_ended(ctx: dict) -> None:
    try:
        await ctx["redis"].hdel(RUNNING_KEY, ctx["job_id"])
    except Exception as exc:  # noqa: BLE001
        logger.debug("[ARQ] job_ended hook skipped: %s", exc)


async def worker_heartbeat_age() -> float | None:
    """Seconds since the last heartbeat, None if there is none at all."""
    pool = await get_arq_pool()
    raw = await pool.get(WORKER_HEARTBEAT_KEY)
    if raw is None:
        return None
    try:
        return max(0.0, time.time() - float(raw))
    except (TypeError, ValueError):
        return None


async def redis_stats() -> dict:
    pool = await get_arq_pool()
    await pool.ping()
    mem = await pool.info("memory")
    return {"used_memory_bytes": int(mem.get("used_memory", 0) or 0)}
