"""The bot's short memory of a conversation: the last few messages of one customer.

Kept in its own Redis (`redis-chat`: no disk saving, memory cap) and never in the
database, so customer message text is never written to disk. A customer's turns
expire TTL_HOURS after their last message. Losing them (a restart, eviction) only
makes the bot forget the last few messages; nothing else depends on them.

The Privacy Policy and the Data Deletion page state TTL_HOURS. Change it here and
those texts change with it (they read this constant).
"""
from __future__ import annotations

import json
import logging
import uuid

import redis

from app.core.settings import settings

logger = logging.getLogger(__name__)

TTL_HOURS = 24
MAX_TURNS = 6
_USER_CHARS = 400
_BOT_CHARS = 200
_PREFIX = "chat:v1:"

_client: redis.Redis | None = None


def _redis() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(settings.CHAT_REDIS_URL, decode_responses=True,
                                       socket_timeout=2, socket_connect_timeout=2)
    return _client


def client() -> redis.Redis:
    """The memory-only Redis connection, shared with the live inbox."""
    return _redis()


def _key(page_id: uuid.UUID | str, psid: str) -> str:
    return f"{_PREFIX}{page_id}:{psid}"


def get_turns(page_id, psid: str) -> list[dict]:
    """The customer's recent turns, oldest first: [{"role": "user"|"bot", "text": ...}]."""
    try:
        raw = _redis().get(_key(page_id, psid))
        return json.loads(raw) if raw else []
    except Exception as exc:  # noqa: BLE001 — no memory is better than no reply
        logger.warning("[CHAT MEMORY] read failed: %s", type(exc).__name__)
        return []


def append_turns(page_id, psid: str, turns: list[tuple[str, str]]) -> None:
    """Add (role, text) turns, keep the last MAX_TURNS and restart the expiry."""
    try:
        kept = get_turns(page_id, psid)
        for role, text in turns:
            kept.append({"role": role, "text": (text or "")[:_USER_CHARS if role == "user" else _BOT_CHARS]})
        _redis().set(_key(page_id, psid), json.dumps(kept[-MAX_TURNS:], ensure_ascii=False),
                     ex=TTL_HOURS * 3600)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[CHAT MEMORY] write failed: %s", type(exc).__name__)


def clear(page_id, psid: str) -> None:
    try:
        _redis().delete(_key(page_id, psid))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[CHAT MEMORY] clear failed: %s", type(exc).__name__)


def purge_page(page_id) -> int:
    """Delete every customer's turns on one Page. Raises if Redis is unreachable
    so a Page delete can report it."""
    r = _redis()
    n = 0
    for key in r.scan_iter(match=f"{_PREFIX}{page_id}:*", count=500):
        n += r.delete(key)
    return n
