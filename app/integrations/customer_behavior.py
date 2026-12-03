"""Slow replies for noisy customers, and per-Page AI spending (Redis).

Slow replies never silence a customer: the bot still answers every message, but later. A customer earns a
noise point for each message the AI labels off-topic or teasing (its own label, never a word list) and for a
burst of messages (more than BURST_MESSAGES within BURST_SECONDS). Every POINTS_PER_STEP points move them one
step up; each step waits FIRST_DELAY_MINUTES x 3^(step-1):

    step 1: 15 min   step 2: 45 min   step 3: 2 h 15   step 4: 6 h 45   step 5: 20 h 15 (the most, inside
    Meta's 24-hour reply window)

A real shopping message moves them one step down; an approved order clears everything. The Page owner can turn
slow replies on or off for any customer in Messages.

Like every rule on a customer, slow replies end 24 hours after the customer's last message (Meta lets a Page reply
only within that window): every customer message renews the 24 hours (`touch`). Daily spend keys last 2 days.
"""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime

import redis

from app.core.settings import settings

_PREFIX = "nuronixis:behavior:v2:"
_TTL = 24 * 3600                         # 24 hours after the customer's last message
FIRST_DELAY_MINUTES = 15
MULTIPLIER = 3
MAX_STEP = 5
POINTS_PER_STEP = 5
BURST_MESSAGES = 10                      # more than this many messages ...
BURST_SECONDS = 120                      # ... within this many seconds is one noise point
NOISE_LABELS = ("off_topic", "teasing")

# gpt-4o-mini list price per token (USD); used only to meter the daily cap.
_PRICE_IN = 0.15 / 1_000_000
_PRICE_OUT = 0.60 / 1_000_000

_client: redis.Redis | None = None


def _redis() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    return _client


def _key(kind: str, page_id, psid: str = "") -> str:
    return f"{_PREFIX}{kind}:{page_id}:{psid}" if psid else f"{_PREFIX}{kind}:{page_id}"


def delay_minutes(step: int) -> int:
    return 0 if step <= 0 else FIRST_DELAY_MINUTES * MULTIPLIER ** (min(step, MAX_STEP) - 1)


def _load(page_id, psid: str, now: float) -> dict:
    raw = _redis().get(_key("slow", page_id, psid))
    return json.loads(raw) if raw else {"points": 0, "since": 0.0, "reason": None, "by_owner": False}


def _save(page_id, psid: str, data: dict) -> None:
    if data["points"] <= 0:
        _redis().delete(_key("slow", page_id, psid))
        return
    _redis().set(_key("slow", page_id, psid), json.dumps(data), ex=_TTL)


def state(page_id: uuid.UUID, psid: str, now: float | None = None) -> dict:
    """{"step": 0..5, "delay_minutes", "reason", "by_owner"} for this customer now."""
    data = _load(page_id, psid, now or time.time())
    step = min(MAX_STEP, data["points"] // POINTS_PER_STEP)
    return {"step": step, "delay_minutes": delay_minutes(step), "reason": data.get("reason") if step else None,
            "by_owner": bool(data.get("by_owner")) and step > 0}


def slow_delay_seconds(page_id: uuid.UUID, psid: str) -> float:
    """How long this customer's messages wait before the bot answers (0 = answer as usual)."""
    return state(page_id, psid)["delay_minutes"] * 60.0


def _add_points(page_id, psid: str, n: int, reason: str) -> int:
    now = time.time()
    data = _load(page_id, psid, now)
    data["points"] = min(MAX_STEP * POINTS_PER_STEP, data["points"] + n)
    data["since"], data["reason"] = now, reason
    _save(page_id, psid, data)
    return min(MAX_STEP, data["points"] // POINTS_PER_STEP)


def record(page_id: uuid.UUID, psid: str, label: str) -> int:
    """Apply the AI's label of one message (or "order_approved"); returns the customer's step."""
    if label in NOISE_LABELS:
        return _add_points(page_id, psid, 1, "off-topic or teasing messages")
    now = time.time()
    data = _load(page_id, psid, now)
    if label == "order_approved":
        data["points"] = 0                                             # a real buyer: no slow replies
    elif label == "shopping" and not data.get("by_owner") and data["points"]:
        data["points"] = max(0, (data["points"] // POINTS_PER_STEP - 1) * POINTS_PER_STEP)   # one step down
    else:
        return min(MAX_STEP, data["points"] // POINTS_PER_STEP)
    _save(page_id, psid, data)
    return min(MAX_STEP, data["points"] // POINTS_PER_STEP)


def note_message(page_id: uuid.UUID, psid: str) -> None:
    """Count one incoming message; a burst (more than BURST_MESSAGES within BURST_SECONDS) is one noise point."""
    key = _key("burst", page_id, psid)
    n = int(_redis().incr(key))
    if n == 1:
        _redis().expire(key, BURST_SECONDS)
    if n == BURST_MESSAGES + 1:
        _add_points(page_id, psid, 1, "many messages in a short time")


def set_slow(page_id: uuid.UUID, psid: str, on: bool) -> None:
    """The owner turns slow replies on (step 1, until turned off) or off (everything starts over)."""
    if not on:
        forget(page_id, psid)
        return
    _save(page_id, psid, {"points": POINTS_PER_STEP, "since": time.time(), "reason": "turned on by you",
                          "by_owner": True})


def touch(page_id: uuid.UUID, psid: str) -> None:
    """The customer wrote: their slow-replies state lasts 24 hours from now."""
    _redis().expire(_key("slow", page_id, psid), _TTL)


def forget(page_id: uuid.UUID, psid: str) -> None:
    _redis().delete(_key("slow", page_id, psid), _key("burst", page_id, psid))


# ── daily AI spend per Page ─────────────────────────────────────────────────

def _day_key(page_id) -> str:
    return _key("spent", page_id, datetime.utcnow().strftime("%Y%m%d"))


def cost_of(prompt_tokens: int, completion_tokens: int) -> float:
    return prompt_tokens * _PRICE_IN + completion_tokens * _PRICE_OUT


def add_cost(page_id: uuid.UUID, usd: float) -> None:
    if usd <= 0:
        return
    r = _redis()
    key = _day_key(page_id)
    r.incrbyfloat(key, usd)
    r.expire(key, 2 * 24 * 3600)


def spent_today(page_id: uuid.UUID) -> float:
    return float(_redis().get(_day_key(page_id)) or 0.0)


def cap_reached(page_id: uuid.UUID) -> bool:
    cap = settings.BOT_DAILY_AI_CAP_USD
    return cap > 0 and spent_today(page_id) >= cap
