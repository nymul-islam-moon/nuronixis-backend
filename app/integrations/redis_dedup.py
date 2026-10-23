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


async def release_mid(mid: str | None) -> None:
    """Undo claim_mid for a message that could not be queued, so Meta's
    redelivery of it is processed instead of dropped as a duplicate.
    Best-effort: if Redis is the reason the enqueue failed, this fails too
    and the claim simply expires with its TTL."""
    if not mid:
        return
    try:
        pool = await get_arq_pool()
        await pool.delete(f"{_KEY_PREFIX}{mid}")
    except Exception as exc:  # noqa: BLE001
        logger.warning("[S9.M1] Could not release mid %s: %s", mid, exc)


# Phase 2 (subscription cost fix) — per-sender frequency cap. A flood of
# distinct (non-duplicate) messages from the same PSID would otherwise sail
# straight past claim_mid and rack up ARQ jobs / LLM calls one by one. This
# is a cheap Redis INCR+EXPIRE counter, checked at the webhook layer BEFORE
# the message is enqueued — same cost-avoidance principle as claim_mid.
_FREQ_KEY_PREFIX = "webhook:freq:"
FREQ_WINDOW_SECONDS = 60
FREQ_MAX_PER_WINDOW = 10  # generous for a real choose-driven conversation


async def claim_frequency(psid: str | None, page_id: str | None) -> bool:
    """Returns True if this sender is still within the per-minute message
    budget (and increments the counter), False if they've exceeded it and
    the message should be dropped without processing.

    Fails open (returns True) if psid/page_id are missing or Redis errors —
    never blocks a legitimate customer over an infra hiccup."""
    if not psid or not page_id:
        return True
    try:
        pool = await get_arq_pool()
        key = f"{_FREQ_KEY_PREFIX}{page_id}:{psid}"
        count = await pool.incr(key)
        if count == 1:
            await pool.expire(key, FREQ_WINDOW_SECONDS)
        if count > FREQ_MAX_PER_WINDOW:
            logger.warning(
                "[Phase2] Frequency cap hit: page=%s psid=%s count=%s", page_id, psid, count
            )
            return False
        return True
    except Exception as exc:
        logger.warning("[Phase2] claim_frequency failed open: %s", exc)
        return True
