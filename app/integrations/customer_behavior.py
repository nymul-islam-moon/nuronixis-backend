"""Per-customer behaviour level and per-Page AI spending (Redis).

Nothing here blocks a customer: the level only changes HOW the bot answers
(lighter AI, slower combining, fewer replies), never WHETHER a real question
gets an answer. Scores come from the AI's own label of each message and from
order approvals — never from word lists. A score halves every 24 hours.

    score  = decayed sum of: off_topic +1, teasing +3, shopping -2,
                             order approved -5 (never below 0)
    level  = normal (< 5)  |  noisy (5..11)  |  abusive (>= 12)

Keys expire on their own (7 days for behaviour, 2 days for daily spend), so
the data is gone with the rest of a customer's chat data.
"""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime

import redis

from app.core.settings import settings

_PREFIX = "nuronixis:behavior:v1:"
_TTL = 7 * 24 * 3600
HALF_LIFE_SECONDS = 24 * 3600
NOISY_AT = 5.0
ABUSIVE_AT = 12.0

DELTAS = {"off_topic": 1.0, "teasing": 3.0, "shopping": -2.0, "browsing": 0.0, "order_approved": -5.0}
QUIET_SECONDS = {"noisy": 10.0, "abusive": 30.0}
ABUSIVE_REPLY_GAP_SECONDS = 60
WASTE_LABELS = ("off_topic", "teasing")
SESSION_SECONDS = 30 * 60               # a session ends after 30 minutes of silence
BAD_TOTAL = 5                           # bad pairs in a session before the conversation goes to an expert
BAD_STREAK = 3                          # ... or this many in a row
WASTE_WINDOW_SECONDS = 3 * 24 * 3600     # the pointless-message count starts over 3 days after its first message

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


def level_for(score: float) -> str:
    return "abusive" if score >= ABUSIVE_AT else "noisy" if score >= NOISY_AT else "normal"


def score(page_id: uuid.UUID, psid: str, now: float | None = None) -> float:
    raw = _redis().get(_key("score", page_id, psid))
    if not raw:
        return 0.0
    data = json.loads(raw)
    elapsed = max(0.0, (now or time.time()) - float(data.get("ts", 0)))
    return float(data.get("score", 0.0)) * 0.5 ** (elapsed / HALF_LIFE_SECONDS)


def level(page_id: uuid.UUID, psid: str) -> str:
    return level_for(score(page_id, psid))


def note_waste(page_id: uuid.UUID, psid: str, label: str) -> int:
    """Count one pointless message (the AI's label is off_topic or teasing); returns the count in the current
    3-day window, 0 for any other label. A confirmed order clears the count (see `record`)."""
    if label not in WASTE_LABELS:
        return 0
    key = _key("waste", page_id, psid)
    n = int(_redis().incr(key))
    if n == 1:
        _redis().expire(key, WASTE_WINDOW_SECONDS)
    return n


def pair(page_id: uuid.UUID, psid: str, bad: bool, text: str = "") -> tuple[int, int]:
    """Count one customer message + bot reply of this session. `bad` is a measurable sign that it went badly;
    the customer sending (almost) the same message again counts as bad too. Returns (bad in total, bad in a row)."""
    key = _key("pairs", page_id, psid)
    raw = _redis().get(key)
    data = json.loads(raw) if raw else {"total": 0, "streak": 0, "last": ""}
    norm = " ".join((text or "").lower().split())
    if norm and norm == data.get("last"):
        bad = True
    data["last"] = norm
    if bad:
        data["total"] += 1
        data["streak"] += 1
    else:
        data["streak"] = 0
    _redis().set(key, json.dumps(data), ex=SESSION_SECONDS)
    return data["total"], data["streak"]


def paused_notice_due(page_id: uuid.UUID, psid: str) -> bool:
    """The page owner paused the bot: a customer who writes gets one static message per 6 hours."""
    return bool(_redis().set(_key("paused_notice", page_id, psid), "1", ex=6 * 3600, nx=True))


def pairs_limit_reached(total: int, streak: int) -> bool:
    return total >= BAD_TOTAL or streak >= BAD_STREAK


def record(page_id: uuid.UUID, psid: str, label: str, now: float | None = None) -> str:
    """Apply one event (an AI label, or "order_approved"); returns the new level."""
    if label == "order_approved":
        _redis().delete(_key("waste", page_id, psid), _key("pairs", page_id, psid))
    delta = DELTAS.get(label, 0.0)
    now = now or time.time()
    new = max(0.0, score(page_id, psid, now) + delta)
    _redis().set(_key("score", page_id, psid), json.dumps({"score": new, "ts": now}), ex=_TTL)
    return level_for(new)


def quiet_for(page_id: uuid.UUID, psid: str) -> float:
    """Seconds of quiet before this customer's batch of messages is answered."""
    return QUIET_SECONDS.get(level(page_id, psid), settings.BOT_COMBINE_QUIET_SECONDS)


def reply_allowed(page_id: uuid.UUID, psid: str, lvl: str) -> bool:
    """Abusive customers get at most one reply per minute; everyone else always."""
    if lvl != "abusive":
        return True
    return bool(_redis().set(_key("replied", page_id, psid), "1", ex=ABUSIVE_REPLY_GAP_SECONDS, nx=True))


def abusive_customers(page_id: uuid.UUID) -> list[dict]:
    """Customers currently at the abusive level on this Page (for the owner's
    "consider flagging" list). psid is returned so the owner can flag them."""
    out = []
    prefix = f"{_PREFIX}score:{page_id}:"
    for key in _redis().scan_iter(match=f"{prefix}*", count=200):
        psid = key[len(prefix):]
        s = score(page_id, psid)
        if s >= ABUSIVE_AT:
            out.append({"psid": psid, "score": round(s, 1)})
    return sorted(out, key=lambda r: -r["score"])


def forget(page_id: uuid.UUID, psid: str) -> None:
    _redis().delete(_key("score", page_id, psid), _key("replied", page_id, psid), _key("waste", page_id, psid),
                 _key("pairs", page_id, psid))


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
