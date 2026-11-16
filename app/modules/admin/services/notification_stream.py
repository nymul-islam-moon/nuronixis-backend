"""The live stream of a Notifications bell (SSE), shared by the super admin's and the managers' routes.

A message on the Redis channel names its recipient; a stream only wakes for its own recipient. A ping goes out
every HEARTBEAT_S so nothing in front of the server (Cloudflare Free ~100 s, nginx 60 s) closes an idle stream.
A stream ends after MAX_LIFETIME_S so the panel reconnects with a fresh ticket: a logged-out or disabled
account cannot keep listening."""
from __future__ import annotations

import asyncio
import json
import logging

from app.integrations import notify_bus

logger = logging.getLogger(__name__)

HEARTBEAT_S = 25.0
MAX_LIFETIME_S = 1800.0
SSE_HEADERS = {"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"}


def _for(msg, recipient: str) -> bool:
    try:
        return json.loads(msg["data"]).get("to") == recipient
    except Exception:  # noqa: BLE001 — an unreadable message is not for anyone
        return False


async def events(recipient: str):
    """SSE: `data: {"type":"changed"}` when this recipient's list changed, a comment ping otherwise."""
    loop = asyncio.get_running_loop()
    ends_at = loop.time() + MAX_LIFETIME_S
    client = pubsub = None
    try:
        client, pubsub = await notify_bus.subscribe()
    except Exception as exc:  # noqa: BLE001 — without Redis the panel falls back to its 30 s refresh
        logger.warning("[NOTIFY-SSE] pub/sub unavailable: %s", type(exc).__name__)
        return
    try:
        yield "retry: 5000\n\n: connected\n\n"
        while loop.time() < ends_at:
            msg = await pubsub.get_message(ignore_subscribe_messages=True,
                                           timeout=min(HEARTBEAT_S, max(0.0, ends_at - loop.time())))
            yield 'data: {"type":"changed"}\n\n' if msg and _for(msg, recipient) else ": ping\n\n"
    except Exception as exc:  # noqa: BLE001 — Redis dropped: end the stream, the panel reconnects
        logger.warning("[NOTIFY-SSE] stream ended: %s", type(exc).__name__)
    finally:
        await notify_bus.close(client, pubsub)
