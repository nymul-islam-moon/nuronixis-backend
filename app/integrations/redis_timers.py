"""Live view of the timers that live in Redis (Console → System → Schedulers).

Each Redis key the system writes ends by itself (a TTL). `snapshot(groups)` walks each Redis once (SCAN, capped)
and, per pattern, counts the keys and finds the soonest end. The ARQ queue's future jobs (a combined or slow
reply waiting for its time) come from `delayed_jobs()`. Read-only; a Redis error gives None counts, never raises.
"""
from __future__ import annotations

import fnmatch
import time

import redis

from app.core.settings import settings
from app.integrations import chat_memory
from app.integrations.arq_queue import DEFAULT_QUEUE_NAME

SCAN_CAP = 200_000          # keys looked at per Redis; above this the counts say "at least"
_BATCH = 500

_main: redis.Redis | None = None


def _client(store: str) -> redis.Redis:
    global _main
    if store == "chat":
        return chat_memory.client()
    if _main is None:
        _main = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True, socket_timeout=3)
    return _main


def _empty(patterns) -> dict:
    return {p: {"keys": None, "next_end": None, "capped": False} for p in patterns}


def snapshot(groups: dict[str, list[str]]) -> dict[str, dict]:
    """groups: store ("main" | "chat") → patterns. Returns pattern → {keys, next_end (unix), capped}.
    A key counts for the first pattern it matches."""
    out: dict[str, dict] = {}
    for store, patterns in groups.items():
        try:
            out.update(_scan(_client(store), patterns))
        except Exception:  # noqa: BLE001 — the panel shows "unknown" instead of failing
            out.update(_empty(patterns))
    return out


def _scan(r: redis.Redis, patterns: list[str]) -> dict[str, dict]:
    stats = {p: {"keys": 0, "next_end": None, "capped": False} for p in patterns}
    batch: list[tuple[str, str]] = []
    seen = 0

    def flush() -> None:
        pipe = r.pipeline(transaction=False)
        for key, _ in batch:
            pipe.pttl(key)
        now = time.time()
        for (_, pat), ttl in zip(batch, pipe.execute()):
            if ttl and ttl > 0:
                end = now + ttl / 1000
                cur = stats[pat]["next_end"]
                stats[pat]["next_end"] = end if cur is None else min(cur, end)
        batch.clear()

    for key in r.scan_iter(count=1000):
        seen += 1
        if seen > SCAN_CAP:
            for s in stats.values():
                s["capped"] = True
            break
        pat = next((p for p in patterns if fnmatch.fnmatchcase(key, p)), None)
        if pat is None:
            continue
        stats[pat]["keys"] += 1
        batch.append((key, pat))
        if len(batch) >= _BATCH:
            flush()
    if batch:
        flush()
    return stats


def count_keys(pattern: str, store: str = "main") -> int | None:
    """How many keys match a pattern right now (None when Redis is unreachable)."""
    try:
        return sum(1 for _ in _client(store).scan_iter(match=pattern, count=500))
    except Exception:  # noqa: BLE001
        return None


def get_int(key: str, store: str = "main") -> int:
    try:
        return int(_client(store).get(key) or 0)
    except Exception:  # noqa: BLE001
        return 0


def delayed_jobs() -> dict:
    """Jobs in the ARQ queue whose time has not come yet: how many, and when the next one runs (unix)."""
    try:
        r = _client("main")
        now_ms = time.time() * 1000
        count = r.zcount(DEFAULT_QUEUE_NAME, f"({now_ms}", "+inf")
        first = r.zrangebyscore(DEFAULT_QUEUE_NAME, f"({now_ms}", "+inf", start=0, num=1, withscores=True)
        return {"keys": count, "next_end": first[0][1] / 1000 if first else None, "capped": False}
    except Exception:  # noqa: BLE001
        return {"keys": None, "next_end": None, "capped": False}
