"""S9.M1 — webhook deduplication via Redis.

Meta retries webhook deliveries when it doesn't get a 200 back fast
enough. Every `messaging.message.mid` is globally unique, so a Redis
SET NX EX gives us idempotency: the first webhook wins, redeliveries
of the same `mid` are dropped.

Rule 3 (integrations only): every direct Redis call in the app must
go through this module (or `arq_queue`), not `redis` / `arq` directly.
"""
from __future__ import annotations

import logging

from app.integrations.arq_queue import get_arq_pool

logger = logging.getLogger(__name__)

DEDUP_TTL_SECONDS = 24 * 60 * 60  # 24h — matches Meta's retry window
_KEY_PREFIX = "webhook:mid:"


async def claim_mid(mid: str | None) -> bool:
    """Atomically claim a Meta message mid. Returns True if the caller
    should process it (first sighting), False if it was already seen
    inside the TTL window.

    Messages without a `mid` (unusual — sticker/reaction events sometimes
    lack one) are always claimed True so nothing is silently dropped."""
    if not mid:
        return True
    pool = await get_arq_pool()
    # SET key value NX EX ttl — atomic claim. redis-py returns True on
    # success, None when the key already existed (NX blocked the write).
    result = await pool.set(f"{_KEY_PREFIX}{mid}", "1", nx=True, ex=DEDUP_TTL_SECONDS)
    claimed = bool(result)
    if not claimed:
        logger.info("[S9.M1] Duplicate webhook mid dropped: %s", mid)
    return claimed
