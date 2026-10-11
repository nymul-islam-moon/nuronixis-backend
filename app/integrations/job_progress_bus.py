"""Job-progress notifications over Redis pub/sub (S9c).

Job-tracker writes publish a tiny "changed" message on `nuronixis:job:{id}`;
open SSE streams wait on that channel instead of polling Postgres twice a
second. The message carries no data — the stream re-reads the job row once
per change, so Postgres stays the single source of truth.
"""
from __future__ import annotations

import logging

import redis

from app.core.settings import settings
from app.integrations.arq_queue import get_arq_pool

logger = logging.getLogger(__name__)

_PREFIX = "nuronixis:job:"

_sync_client: redis.Redis | None = None


def _sync_redis() -> redis.Redis:
    global _sync_client
    if _sync_client is None:
        _sync_client = redis.Redis.from_url(
            settings.REDIS_URL, socket_timeout=0.5, socket_connect_timeout=0.5,
        )
    return _sync_client


def channel(job_id) -> str:
    return f"{_PREFIX}{job_id}"


def publish_changed(job_id) -> None:
    """Fire-and-forget from sync code. A lost notification only delays the
    stream until its fallback re-check."""
    try:
        _sync_redis().publish(channel(job_id), "1")
    except Exception as exc:  # noqa: BLE001
        logger.debug("[JOB BUS] publish failed for %s: %s", job_id, exc)


async def subscribe(job_id):
    """Async pubsub subscribed to the job's channel. Caller must close it."""
    pool = await get_arq_pool()
    pubsub = pool.pubsub()
    await pubsub.subscribe(channel(job_id))
    return pubsub
