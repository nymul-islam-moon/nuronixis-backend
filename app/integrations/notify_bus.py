"""Tells every open admin panel that the notification list changed (Redis publish).

The panel keeps a live stream open (see the notifications router); this is the sending side. A failure here is
logged and ignored: the notification is already saved and the bell also refreshes on its own every 30 seconds.
"""
from __future__ import annotations

import json
import logging

import redis
import redis.asyncio as aioredis

from app.core.settings import settings

logger = logging.getLogger(__name__)

CHANNEL = "nuronixis:admin-notifications"
_client: redis.Redis | None = None


def _r() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True, socket_timeout=1.0)
    return _client


def publish_changed() -> None:
    try:
        _r().publish(CHANNEL, json.dumps({"type": "changed"}))
    except Exception as exc:  # noqa: BLE001 — never break the action that caused the notification
        logger.warning("[NOTIFY] publish failed: %s", type(exc).__name__)


async def subscribe():
    """(client, pubsub) for one open admin stream. The caller closes both with `close`."""
    client = aioredis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        pubsub = client.pubsub()
        await pubsub.subscribe(CHANNEL)
    except Exception:
        await client.aclose()
        raise
    return client, pubsub


async def close(client, pubsub) -> None:
    for step in (pubsub.unsubscribe, pubsub.aclose, client.aclose):
        try:
            await step()
        except Exception:  # noqa: BLE001 — closing must never raise out of a finished stream
            pass
