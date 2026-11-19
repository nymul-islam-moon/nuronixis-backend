"""What the page owner sees in the Messages screen: each customer's recent messages, live.

Kept in the memory-only Redis (`redis-chat`, see chat_memory.py), never in the database, so customer
text is never written to disk. Everything about one customer (the messages, the name, the pause and
the hold) disappears together TTL_HOURS after the customer's LAST message; replies from the bot or the
owner do not extend it. The Privacy Policy says so (it reads chat_memory.TTL_HOURS).

Per Page the newest MAX_CUSTOMERS customers are kept, and per customer the newest MAX_MESSAGES messages
of at most MAX_TEXT_CHARS characters each, so a Page can never use more than a few megabytes.

Keys are by the Meta page id. Per customer: `inbox:v1:{page}:{psid}:m` (list of messages) and `...:h` (hash: name,
last_customer_at, pause_until, hold_until); per Page `inbox:v1:{page}:idx` (customers by last message).
"""
from __future__ import annotations

import json
import logging
import time

from app.integrations import chat_memory

logger = logging.getLogger(__name__)

MAX_CUSTOMERS = 50
MAX_MESSAGES = 30
MAX_TEXT_CHARS = 2000           # Messenger's own limit: the owner sees the whole reply
HOLD_SECONDS = 60                 # the bot stays silent this long after an owner message
PAUSE_MINUTES = (15, 30, 60, 120)
DEFAULT_PAUSE_MINUTES = 30

WRITERS = ("customer", "auto", "owner_panel", "owner_messenger")
_PREFIX = "inbox:v1:"


def _now() -> float:
    return time.time()


def _r():
    return chat_memory.client()


def _base(page_id, psid: str) -> str:
    return f"{_PREFIX}{page_id}:{psid}"


def _idx(page_id) -> str:
    return f"{_PREFIX}{page_id}:idx"


def _expires_at(last_customer_at: float) -> int:
    return int(last_customer_at + chat_memory.TTL_HOURS * 3600)


def add_message(page_id, psid: str, writer: str, text: str, mid: str | None = None) -> bool:
    """Record one message. A customer message creates or refreshes the customer; any other writer
    only adds to a customer who is still here. Returns False when nothing was recorded (a repeat of
    a message id already shown, or no such customer). Never raises: a Redis problem must not stop a reply."""
    if writer not in WRITERS:
        raise ValueError(f"unknown writer {writer!r}")
    try:
        r = _r()
        base = _base(page_id, psid)
        now = _now()
        if writer == "customer":
            r.hset(f"{base}:h", mapping={"last_customer_at": now})
        elif not r.exists(f"{base}:h"):
            return False
        if mid:
            for raw in r.lrange(f"{base}:m", 0, -1):
                if json.loads(raw).get("mid") == mid:
                    return False
        record = {"who": writer, "text": (text or "")[:MAX_TEXT_CHARS], "at": now, "mid": mid}
        r.rpush(f"{base}:m", json.dumps(record, ensure_ascii=False))
        r.ltrim(f"{base}:m", -MAX_MESSAGES, -1)
        last = float(r.hget(f"{base}:h", "last_customer_at") or now)
        exp = _expires_at(last)
        r.expireat(f"{base}:m", exp)
        r.expireat(f"{base}:h", exp)
        if writer == "customer":
            _touch_index(page_id, psid, last)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("[LIVE INBOX] write failed: %s", type(exc).__name__)
        return False


def _touch_index(page_id, psid: str, last: float) -> None:
    r = _r()
    idx = _idx(page_id)
    r.zadd(idx, {psid: last})
    r.expireat(idx, _expires_at(last))
    extra = r.zcard(idx) - MAX_CUSTOMERS
    if extra > 0:
        for old in r.zrange(idx, 0, extra - 1):      # the customers with the oldest last message
            delete_customer(page_id, old)


def set_name(page_id, psid: str, name: str | None, picture: str | None = None) -> None:
    """Remember the customer's name and the ADDRESS of their profile picture (never the image) for as long as
    the customer is here. Passing nothing records that the lookup was tried, so a customer whose profile
    Meta will not give is not asked for again."""
    try:
        r = _r()
        key = f"{_base(page_id, psid)}:h"
        if r.exists(key):
            r.hset(key, mapping={"name_tried": 1, **({"name": name[:80]} if name else {}),
                                 **({"pic": picture[:1000]} if picture else {})})
    except Exception as exc:  # noqa: BLE001
        logger.warning("[LIVE INBOX] name failed: %s", type(exc).__name__)


def needs_name(page_id, psid: str) -> bool:
    """True while the customer is here, has no name and no lookup was tried yet."""
    try:
        name, tried = _r().hmget(f"{_base(page_id, psid)}:h", "name", "name_tried")
        return not name and not tried and _r().exists(f"{_base(page_id, psid)}:h") == 1
    except Exception:  # noqa: BLE001
        return False


def _info(psid: str, h: dict) -> dict:
    now = _now()
    until = max(float(h.get("pause_until") or 0), float(h.get("hold_until") or 0))
    return {
        "psid": psid,
        "name": h.get("name") or None,
        "picture": h.get("pic") or None,
        "last_customer_at": float(h.get("last_customer_at") or 0),
        "paused_until": float(h["pause_until"]) if float(h.get("pause_until") or 0) > now else None,
        "silenced_until": until if until > now else None,
        "expires_at": _expires_at(float(h.get("last_customer_at") or now)),
    }


def get_chat(page_id, psid: str) -> dict | None:
    """The customer and their messages (oldest first), or None when they are gone."""
    try:
        r = _r()
        base = _base(page_id, psid)
        h = r.hgetall(f"{base}:h")
        if not h:
            return None
        return {**_info(psid, h), "messages": [json.loads(m) for m in r.lrange(f"{base}:m", 0, -1)]}
    except Exception as exc:  # noqa: BLE001
        logger.warning("[LIVE INBOX] read failed: %s", type(exc).__name__)
        return None


def list_customers(page_id) -> list[dict]:
    """The Page's customers, newest customer message first, each with their last message."""
    try:
        r = _r()
        out = []
        for psid in r.zrevrange(_idx(page_id), 0, MAX_CUSTOMERS - 1):
            base = _base(page_id, psid)
            h = r.hgetall(f"{base}:h")
            if not h:                                  # expired: drop the index entry too
                r.zrem(_idx(page_id), psid)
                continue
            last_raw = r.lindex(f"{base}:m", -1)
            last = json.loads(last_raw) if last_raw else {}
            out.append({**_info(psid, h), "last_message": last.get("text", ""),
                        "last_message_at": last.get("at"), "last_writer": last.get("who")})
        return out
    except Exception as exc:  # noqa: BLE001
        logger.warning("[LIVE INBOX] list failed: %s", type(exc).__name__)
        return []


def _set_until(page_id, psid: str, field: str, seconds: float) -> bool:
    try:
        r = _r()
        key = f"{_base(page_id, psid)}:h"
        if not r.exists(key):
            return False
        r.hset(key, field, _now() + seconds)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("[LIVE INBOX] %s failed: %s", field, type(exc).__name__)
        return False


def hold(page_id, psid: str) -> bool:
    """The owner just wrote: the bot stays silent until HOLD_SECONDS after this moment."""
    return _set_until(page_id, psid, "hold_until", HOLD_SECONDS)


def pause(page_id, psid: str, minutes: int = DEFAULT_PAUSE_MINUTES) -> bool:
    if minutes not in PAUSE_MINUTES:
        raise ValueError(f"pause must be one of {PAUSE_MINUTES} minutes")
    return _set_until(page_id, psid, "pause_until", minutes * 60)


def resume(page_id, psid: str) -> bool:
    """Cancel both the pause and the hold: the bot answers again."""
    try:
        r = _r()
        key = f"{_base(page_id, psid)}:h"
        if not r.exists(key):
            return False
        r.hdel(key, "pause_until", "hold_until")
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("[LIVE INBOX] resume failed: %s", type(exc).__name__)
        return False


def bot_is_silenced(page_id, psid: str) -> bool:
    """True while the owner's pause or hold is running. A Redis problem means: not silenced."""
    try:
        h = _r().hmget(f"{_base(page_id, psid)}:h", "pause_until", "hold_until")
        return max(float(h[0] or 0), float(h[1] or 0)) > _now()
    except Exception:  # noqa: BLE001
        return False


def once_per(page_id, psid: str, what: str, seconds: int) -> bool:
    """True the first time `what` is asked for this customer within `seconds` (a rate limit for signals sent to
    Meta). On a Redis problem it answers True: a lost limit only means one extra signal."""
    try:
        return bool(_r().set(f"{_base(page_id, psid)}:once:{what}", "1", nx=True, ex=max(1, int(seconds))))
    except Exception:  # noqa: BLE001
        return True


def delete_customer(page_id, psid: str) -> None:
    """Erase the customer: messages, name, pause, hold and the place in the list."""
    try:
        r = _r()
        base = _base(page_id, psid)
        r.delete(f"{base}:m", f"{base}:h")
        r.zrem(_idx(page_id), psid)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[LIVE INBOX] delete failed: %s", type(exc).__name__)


def purge_page(page_id) -> int:
    """Delete every customer's inbox of one Page. Raises if Redis is unreachable, like chat_memory."""
    r = _r()
    n = 0
    for key in r.scan_iter(match=f"{_PREFIX}{page_id}:*", count=500):
        n += r.delete(key)
    return n
