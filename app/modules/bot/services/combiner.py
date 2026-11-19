"""Message combiner: answer a burst of quick messages once.

Free-text messages (not system commands, forms, links or attachments) are put in
a short per-customer buffer instead of being answered one by one. When the
customer has been quiet for a moment, everything in the buffer is processed
together: one AI call, one reply, one package credit. System commands are never
buffered. The AI engine only; `BOT_COMBINE_QUIET_SECONDS=0` turns it off.

Slow replies (integrations/customer_behavior): a noisy customer's messages wait the delay of their step
(15 min x 3 per step), counted from the first message of the batch, and are then answered together. Commands,
order forms and links are never delayed.

Redis keys (all expire on their own, so nothing can be stuck):
    nuronixis:combine:buf:{page}:{psid}      list of {"text", "mid"} (oldest first)
    nuronixis:combine:last:{page}:{psid}     time of the newest message
    nuronixis:combine:first:{page}:{psid}    time of the oldest message in the batch
    nuronixis:combine:quiet:{page}:{psid}    quiet time chosen for this batch
    nuronixis:combine:pending:{page}:{psid}  "a flush job is scheduled"
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass

from app.core.database import SessionLocal
from app.core.settings import settings
from app.modules.bot.services.ai import command_gate
from app.modules.catalog.services import product_service
from app.integrations import customer_behavior
from app.modules.customers.services import orders
from app.modules.pages.services import page_service

_PREFIX = "nuronixis:combine:"
_KEY_TTL = 300
MAX_BATCH = 20
MAX_WAIT_FACTOR = 3          # a batch is answered after at most 3x the quiet time
MAX_TEXT_CHARS = 300         # longer messages take the normal path (its own length reply)
# A very short message ("hi", "hello bhai") is usually an opener: the real question follows a few seconds later.
# It waits longer so both are answered together. By length only, never a word list.
OPENER_MAX_WORDS = 2
OPENER_MAX_CHARS = 15
OPENER_QUIET_SECONDS = 12.0


def _key(kind: str, page_id: str, psid: str) -> str:
    return f"{_PREFIX}{kind}:{page_id}:{psid}"


@dataclass
class Plan:
    buffer: bool
    quiet: float = 0.0
    access_token: str | None = None
    slow: bool = False          # a slow-replies customer: answer `quiet` seconds after the first message


def _plan(page_id: str, psid: str, text: str) -> Plan:
    """Sync part (database): may this message wait for its neighbours, and how long?"""
    db = SessionLocal()
    try:
        page = page_service.get_page_by_meta_id(db, page_id)
        if page is None or not page.is_meta_connected:
            return Plan(False)
        if page.bot_off_by:
            return Plan(False)   # the bot is off: the normal path drops it
        try:
            customer_behavior.note_message(page.id, psid)            # a burst of messages is noise
            slow = customer_behavior.slow_delay_seconds(page.id, psid)
        except Exception:  # noqa: BLE001 — Redis trouble never delays a customer
            slow = 0.0
        if slow > 0:
            return Plan(True, slow, page.meta_page_access_token, slow=True)
        if settings.BOT_COMBINE_QUIET_SECONDS <= 0:
            return Plan(False)
        if product_service.find_product_by_name(db, page.id, text) is not None:
            return Plan(False)   # an exact product name is a command: answer at once
        quiet = settings.BOT_COMBINE_QUIET_SECONDS
        if len(text.split()) <= OPENER_MAX_WORDS and len(text.strip()) <= OPENER_MAX_CHARS:
            quiet = max(quiet, OPENER_QUIET_SECONDS)
        return Plan(True, quiet, page.meta_page_access_token)
    finally:
        db.close()


def is_free_text(event: dict) -> str | None:
    """The message text when this event is plain free text, else None."""
    message = event.get("message") or {}
    text = message.get("text")
    if not text or message.get("is_echo") or message.get("attachments") or event.get("postback"):
        return None
    if len(text) > MAX_TEXT_CHARS or "http" in text.lower():
        return None
    if command_gate.system_command(text) is not None:
        return None
    if orders.has_form_signal(orders.try_parse_order_form(text)):
        return None
    return text


async def try_buffer(redis, event: dict, page_id: str, *, typing=None) -> bool:
    """Put the event in the customer's buffer and schedule the flush. Returns True
    when the event was buffered (the caller must not process it now)."""
    if event.get("_combined"):
        return False
    psid = (event.get("sender") or {}).get("id")
    text = is_free_text(event)
    if not psid or text is None:
        return False

    plan = await asyncio.to_thread(_plan, page_id, psid, text)
    if not plan.buffer:
        return False

    now = time.time()
    ttl = int(max(_KEY_TTL, plan.quiet + _KEY_TTL))          # a slow batch must outlive its delay
    mid = (event.get("message") or {}).get("mid")
    buf = _key("buf", page_id, psid)
    await redis.rpush(buf, json.dumps({"text": text, "mid": mid}))
    await redis.expire(buf, ttl)
    await redis.set(_key("last", page_id, psid), repr(now), ex=ttl)
    first_is_new = await redis.set(_key("first", page_id, psid), repr(now), ex=ttl, nx=True)
    if first_is_new or not plan.slow:
        await redis.set(_key("quiet", page_id, psid), repr(plan.quiet), ex=ttl)
        await redis.set(_key("slow", page_id, psid), "1" if plan.slow else "0", ex=ttl)

    if typing is not None and not plan.slow:
        await typing(psid, page_id, plan.access_token)
    if await redis.set(_key("pending", page_id, psid), "1", ex=ttl, nx=True):
        await redis.enqueue_job("flush_combined_messages_task", page_id, psid, _defer_by=plan.quiet)
    return True


async def take_ready(redis, page_id: str, psid: str) -> tuple[list[dict], float]:
    """(messages, wait). `wait` > 0: the customer is still typing, retry after that
    many seconds. Otherwise the buffer was emptied and its messages are returned."""
    now = time.time()
    last = float(await redis.get(_key("last", page_id, psid)) or 0)
    first = float(await redis.get(_key("first", page_id, psid)) or now)
    quiet = float(await redis.get(_key("quiet", page_id, psid)) or settings.BOT_COMBINE_QUIET_SECONDS)
    slow = (await redis.get(_key("slow", page_id, psid))) == "1"
    buf_len = await redis.llen(_key("buf", page_id, psid))
    if slow:                                     # slow replies: the delay counts from the first message
        left = quiet - (now - first)
        if left > 0.05:
            return [], left
    else:
        quiet_left = quiet - (now - last)
        patience_left = quiet * MAX_WAIT_FACTOR - (now - first)
        if quiet_left > 0.05 and patience_left > 0 and buf_len < MAX_BATCH:
            return [], min(quiet_left, patience_left)

    await redis.delete(_key("pending", page_id, psid))
    raw = await redis.lrange(_key("buf", page_id, psid), 0, -1)
    await redis.delete(_key("buf", page_id, psid), _key("first", page_id, psid),
                       _key("last", page_id, psid), _key("quiet", page_id, psid), _key("slow", page_id, psid))
    return [json.loads(r) for r in raw], 0.0


MAX_COMBINED_CHARS = 290     # under the bot's 300-character chat limit


def combined_event(psid: str, messages: list[dict]) -> dict:
    """One synthetic event holding the buffered messages, oldest first. When they
    are too long for one chat message the newest ones are kept (what the customer
    wants now), never an error reply."""
    kept: list[str] = []
    total = 0
    for m in reversed(messages):
        text = m["text"]
        if kept and total + 1 + len(text) > MAX_COMBINED_CHARS:
            break
        kept.append(text[:MAX_COMBINED_CHARS])
        total += len(kept[-1]) + 1
    return {
        "sender": {"id": psid},
        "message": {"mid": (messages[-1].get("mid") or uuid.uuid4().hex), "text": "\n".join(reversed(kept))},
        "_combined": True,
    }


def forget(page_id: str, psid: str) -> None:
    """The customer was deleted: drop anything still waiting in their buffer (sync; `page_id` is Meta's)."""
    import redis as redis_sync
    r = redis_sync.Redis.from_url(settings.REDIS_URL)
    r.delete(*[_key(k, page_id, psid) for k in ("buf", "first", "last", "quiet", "slow", "pending")])
