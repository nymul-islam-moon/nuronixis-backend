"""The Bot Tester's daily AI spend, shared by single messages, scenarios and load runs."""
from __future__ import annotations

import os
from datetime import datetime

import redis

from app.core.settings import settings

TESTER_DAILY_COST_USD = float(os.getenv("TESTER_DAILY_COST_USD", "100.0"))

_redis_client: redis.Redis | None = None


def _redis() -> redis.Redis:
    global _redis_client
    if _redis_client is None:
        _redis_client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True,
                                             socket_timeout=2, socket_connect_timeout=2)
    return _redis_client


def _cost_key() -> str:
    return f"nuronixis:tester:cost:{datetime.utcnow():%Y%m%d}"


def spent_today() -> float:
    try:
        return float(_redis().get(_cost_key()) or 0.0)
    except Exception:  # noqa: BLE001 — a Redis blip must not take the tester down
        return 0.0


def add_cost(usd: float) -> None:
    if usd <= 0:
        return
    try:
        key = _cost_key()
        _redis().incrbyfloat(key, usd)
        _redis().expire(key, 2 * 24 * 3600)
    except Exception:  # noqa: BLE001
        pass


def remaining() -> float:
    return max(0.0, TESTER_DAILY_COST_USD - spent_today())
