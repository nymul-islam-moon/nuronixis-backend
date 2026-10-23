"""Redis-backed sliding-window rate limiter shared across all ARQ workers.

Safe targets — 20% of actual account limits (verified via API headers):
  GPT-4o-mini            : 30 000 RPM  →  6 000 RPM
  text-embedding-3-small : 10 000 RPM  →  2 000 RPM

Every worker container and every concurrent job shares the same Redis
counters, so the total rate is always respected no matter how many
workers are running.

Override via env vars if the OpenAI account tier changes:
  OPENAI_LLM_RPM_LIMIT   (default 6000)
  OPENAI_EMBED_RPM_LIMIT (default 2000)
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid

import redis
import redis.asyncio as aioredis

logger = logging.getLogger(__name__)

# ── Safe-target limits (20 % of actual tier) ──────────────────────────────────
LLM_LIMIT_PER_MIN:   int = int(os.getenv("OPENAI_LLM_RPM_LIMIT",  "6000"))
EMBED_LIMIT_PER_MIN: int = int(os.getenv("OPENAI_EMBED_RPM_LIMIT", "2000"))

_WINDOW:        int   = 60    # sliding window in seconds
_POLL_INTERVAL: float = 0.15  # seconds to wait when at limit before retrying

# Lua script — atomic sliding-window check-and-claim.
# Returns 1 if a slot was claimed, 0 if the limit is already reached.
_LUA = """
local key   = KEYS[1]
local now   = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local mem   = ARGV[3]
local win   = tonumber(ARGV[4])
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - win)
local cnt = tonumber(redis.call('ZCARD', key))
if cnt < limit then
    redis.call('ZADD', key, now, mem)
    redis.call('EXPIRE', key, win + 5)
    return 1
end
return 0
"""

# ── Connection pools (one sync, one async) ────────────────────────────────────
_REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")

_sync_pool:  redis.ConnectionPool | None       = None
_async_pool: aioredis.ConnectionPool | None    = None


def _sync_client() -> redis.Redis:
    global _sync_pool
    if _sync_pool is None:
        _sync_pool = redis.ConnectionPool.from_url(_REDIS_URL, max_connections=20)
    return redis.Redis(connection_pool=_sync_pool)


def _async_client() -> aioredis.Redis:
    global _async_pool
    if _async_pool is None:
        _async_pool = aioredis.ConnectionPool.from_url(_REDIS_URL, max_connections=20)
    return aioredis.Redis(connection_pool=_async_pool)


# ── Public helpers ────────────────────────────────────────────────────────────

def acquire_llm_sync() -> None:
    """Block (in thread) until a GPT rate-limit slot is available."""
    _claim_sync("rl:llm", LLM_LIMIT_PER_MIN)


def acquire_embed_sync() -> None:
    """Block (in thread) until an embedding rate-limit slot is available."""
    _claim_sync("rl:embed", EMBED_LIMIT_PER_MIN)


async def acquire_llm() -> None:
    """Block (async) until a GPT rate-limit slot is available."""
    await _claim_async("rl:llm", LLM_LIMIT_PER_MIN)


async def acquire_embed() -> None:
    """Block (async) until an embedding rate-limit slot is available."""
    await _claim_async("rl:embed", EMBED_LIMIT_PER_MIN)


# ── Internals ─────────────────────────────────────────────────────────────────

def _claim_sync(key: str, limit: int) -> None:
    r = _sync_client()
    while True:
        try:
            ok = r.eval(_LUA, 1, key, time.time(), limit, uuid.uuid4().hex, _WINDOW)
            if ok == 1:
                return
        except Exception as exc:
            # Redis unavailable — fail open so enrichment is never blocked by infra
            logger.warning("[RATE_LIMITER] Redis error (%s) — allowing call", exc)
            return
        time.sleep(_POLL_INTERVAL)


async def _claim_async(key: str, limit: int) -> None:
    r = _async_client()
    while True:
        try:
            ok = await r.eval(_LUA, 1, key, time.time(), limit, uuid.uuid4().hex, _WINDOW)
            if ok == 1:
                return
        except Exception as exc:
            logger.warning("[RATE_LIMITER] Redis error (%s) — allowing call", exc)
            return
        await asyncio.sleep(_POLL_INTERVAL)
