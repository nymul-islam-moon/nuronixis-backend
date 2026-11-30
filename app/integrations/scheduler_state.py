"""Scheduler state in Redis (main): job locks, each job's last run, and the next due time of each maintenance step.

Nothing here is the only copy of business data. Pages, orders, subscriptions and deletion requests stay in
Postgres; a due time can always be recalculated from Postgres (maintenance_service.recompute_due), a lost lock
only skips one run, and the last run is also written to Postgres (failures at once, others every few hours).

Every call fails open: if Redis cannot be reached, marking a due time is skipped (the hourly run and the
startup recalculation still find the work) and the caller is never interrupted.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

import redis

from app.core.settings import settings

logger = logging.getLogger(__name__)

# The Maintenance job's steps (maintenance_service.STEPS). Code that creates new work marks the step due.
CUSTOMER_DATA = "customer_data"
TESTER_DATA = "tester_data"
STUCK_PRODUCTS = "stuck_products"
PAGE_DELETIONS = "page_deletions"
SUBSCRIPTIONS = "subscriptions"
TEST_LAB_LOGS = "test_lab_logs"
TABLE_RETENTION = "table_retention"
ORDER_EXPORT = "order_export"

# Steps that run at their exact due time (a 30-second check in the worker). Every other step waits for the
# hourly run, so the bulk cleanups stay batched and the database is touched rarely.
EXACT_STEPS = (PAGE_DELETIONS, SUBSCRIPTIONS)

_PREFIX = "nuronixis:sched:"
_DUE = _PREFIX + "due"                  # sorted set: member = step key, score = when it is next due (epoch s)
_client: Optional[redis.Redis] = None

# Delete the lock only when it still holds our token (a lock that expired and was taken by another run stays).
_RELEASE = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"


def _r() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True, socket_timeout=2.0)
    return _client


# ── Locks ──────────────────────────────────────────────────────────────────────

def acquire(key: str, ttl_seconds: int) -> Optional[str]:
    """Take the lock of a job. Returns a token to release it with, or None when it is already running."""
    token = f"{time.time():.0f}:{uuid.uuid4().hex}"
    return token if _r().set(_PREFIX + "lock:" + key, token, nx=True, ex=ttl_seconds) else None


def release(key: str, token: str) -> None:
    try:
        _r().eval(_RELEASE, 1, _PREFIX + "lock:" + key, token)
    except redis.RedisError:
        logger.warning("[SCHED-STATE] could not release lock %s (it expires by itself)", key)


def running_since(key: str) -> Optional[float]:
    """When the running job started (epoch s), or None when it is not running."""
    try:
        token = _r().get(_PREFIX + "lock:" + key)
    except redis.RedisError:
        return None
    if not token:
        return None
    try:
        return float(token.split(":", 1)[0])
    except ValueError:
        return None


# ── Due times of the maintenance steps ─────────────────────────────────────────

def mark_due(step: str, when_ts: float) -> None:
    """New work for a step: make it due no later than when_ts (an earlier due time is kept)."""
    try:
        _r().zadd(_DUE, {step: when_ts}, lt=True)
    except redis.RedisError:
        logger.debug("[SCHED-STATE] mark_due %s skipped (Redis unavailable)", step)


def mark_due_at(step: str, when: datetime) -> None:
    """mark_due with a naive UTC datetime (how the database stores times)."""
    mark_due(step, when.replace(tzinfo=timezone.utc).timestamp())


def mark_due_now(step: str) -> None:
    """Something changed that the step must look at on its next run."""
    mark_due(step, time.time())


def set_due(step: str, when_ts: Optional[float]) -> None:
    """Set a step's next due time exactly (after a run or a recalculation); None = nothing pending."""
    if when_ts is None:
        _r().zrem(_DUE, step)
    else:
        _r().zadd(_DUE, {step: when_ts})


def due_steps(now_ts: float) -> set[str]:
    return set(_r().zrangebyscore(_DUE, "-inf", now_ts))


def exact_due(now_ts: float) -> bool:
    """True when a step that runs at its exact time is due. One Redis read, no database."""
    try:
        return bool(due_steps(now_ts) & set(EXACT_STEPS))
    except redis.RedisError:
        return False


def all_due() -> dict[str, float]:
    try:
        return {k: float(v) for k, v in _r().zrange(_DUE, 0, -1, withscores=True)}
    except redis.RedisError:
        return {}


def has_due_list() -> bool:
    """False when the due list is gone (Redis was emptied): the caller recalculates it from Postgres."""
    return bool(_r().exists(_PREFIX + "due-ready"))


def mark_due_list_ready() -> None:
    _r().set(_PREFIX + "due-ready", "1")


# ── Last run of a job ──────────────────────────────────────────────────────────

def save_last(key: str, data: dict) -> None:
    try:
        _r().set(_PREFIX + "last:" + key, json.dumps(data, default=str))
    except redis.RedisError:
        logger.warning("[SCHED-STATE] could not save the last run of %s", key)


def get_last(key: str) -> Optional[dict]:
    try:
        raw = _r().get(_PREFIX + "last:" + key)
    except redis.RedisError:
        return None
    return json.loads(raw) if raw else None


def claim_once(name: str, every_seconds: int) -> bool:
    """True once per every_seconds for a name (a debounce): the caller that gets True does the work."""
    try:
        return bool(_r().set(_PREFIX + "once:" + name, "1", nx=True, ex=every_seconds))
    except redis.RedisError:
        return False


def db_write_due(key: str, every_seconds: int) -> bool:
    """True at most once per every_seconds per job: when a quiet successful run should also be written to Postgres."""
    return claim_once("dbwrite:" + key, every_seconds) or not _redis_ok()


def _redis_ok() -> bool:
    try:
        return bool(_r().ping())
    except redis.RedisError:
        return False


# ── Small cache for settings read on every run ─────────────────────────────────

def cache_get(name: str) -> Optional[str]:
    try:
        return _r().get(_PREFIX + "cache:" + name)
    except redis.RedisError:
        return None


def cache_set(name: str, value: str, ttl_seconds: int) -> None:
    try:
        _r().set(_PREFIX + "cache:" + name, value, ex=ttl_seconds)
    except redis.RedisError:
        pass


def cache_drop(name: str) -> None:
    try:
        _r().delete(_PREFIX + "cache:" + name)
    except redis.RedisError:
        pass


# ── Small daily counters (a limit per name and day) ────────────────────────────

def take(name: str, limit: int, ttl_seconds: int) -> tuple[bool, int]:
    """Use one of `limit` allowed uses of `name`. Returns (allowed, uses so far including this one).
    The counter ends by itself after ttl_seconds; if Redis cannot be reached the use is allowed."""
    key = _PREFIX + "count:" + name
    try:
        n = _r().incr(key)
        if n == 1:
            _r().expire(key, ttl_seconds)
        if n > limit:
            _r().decr(key)
            return False, limit
        return True, n
    except redis.RedisError:
        return True, 0


def give_back(name: str) -> None:
    """Return one use taken by take() (the work failed, so it must not count)."""
    try:
        _r().decr(_PREFIX + "count:" + name)
    except redis.RedisError:
        pass


def used(name: str) -> int:
    try:
        return int(_r().get(_PREFIX + "count:" + name) or 0)
    except (redis.RedisError, ValueError):
        return 0
