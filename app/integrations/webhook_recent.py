"""Recent webhook records of handled messages, kept in Redis (main) instead of Postgres.

A successful message only needs a short-lived audit line (who, when, status): no business data, and it is erased
24 hours after the customer's last message anyway. Failed records stay in Postgres (webhook_service.record_webhook_events).

  key    nuronixis:webhook:recent   sorted set, member = JSON record, score = created time (epoch s)
  limit  MAX_RECORDS newest records, none older than KEEP_SECONDS (trimmed on every write and by Customer data)

Writes return False when Redis fails, so the caller falls back to Postgres. Reads/erasures fail open.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Optional

import redis

from app.integrations import scheduler_state

logger = logging.getLogger(__name__)

KEY = "nuronixis:webhook:recent"
KEEP_SECONDS = 24 * 3600
MAX_RECORDS = 5000


def add(records: list[dict]) -> bool:
    """Store finished records (id, page_id, event_type, sender_psid, status, error_message). False = not stored."""
    now = time.time()
    try:
        pipe = scheduler_state._r().pipeline()
        pipe.zadd(KEY, {json.dumps({**r, "id": str(r["id"]), "created_at": now}, separators=(",", ":")): now
                        for r in records})
        pipe.zremrangebyscore(KEY, "-inf", now - KEEP_SECONDS)
        pipe.zremrangebyrank(KEY, 0, -MAX_RECORDS - 1)
        pipe.expire(KEY, KEEP_SECONDS + 3600)
        pipe.execute()
        return True
    except redis.RedisError:
        logger.warning("[WEBHOOK-RECENT] Redis unavailable: records go to Postgres")
        return False


def _all() -> list[dict]:
    try:
        return [json.loads(m) for m in scheduler_state._r().zrevrange(KEY, 0, -1)]
    except (redis.RedisError, ValueError):
        return []


def list_records(page_id: Optional[str] = None, status: Optional[str] = None) -> list[dict]:
    """Newest first, filtered like the admin events list."""
    return [r for r in _all()
            if (not page_id or r["page_id"] == page_id) and (not status or r["status"] == status)]


def _remove(match) -> int:
    try:
        r = scheduler_state._r()
        members = [m for m in r.zrange(KEY, 0, -1) if match(json.loads(m))]
        return r.zrem(KEY, *members) if members else 0
    except (redis.RedisError, ValueError):
        logger.warning("[WEBHOOK-RECENT] could not erase records")
        return 0


def delete_for_sender(page_id: str, psid: str) -> int:
    return _remove(lambda r: r["page_id"] == page_id and r.get("sender_psid") == psid)


def delete_for_page(page_id: str) -> int:
    return _remove(lambda r: r["page_id"] == str(page_id))


def delete_older_than(cutoff_ts: float) -> int:
    try:
        return scheduler_state._r().zremrangebyscore(KEY, "-inf", cutoff_ts)
    except redis.RedisError:
        return 0
