"""N69 — Redis side of login protection and the admin IP list.

- `sec:allow` (sorted set): IPs on the admin IP list, scored by their expiry
  (unix seconds; PERMANENT for no expiry). The DB is the source of truth; this
  is the fast copy the request middleware reads, and expired entries drop out
  by themselves.
- `sec:lock`: "1" while the admin IP lock is on.
- `sec:pair:<ip>:<kind>:<user>` / `sec:ipf:<ip>`: failed logins within 15 min.
- `sec:cool:p:<ip>:<kind>:<user>` / `sec:cool:i:<ip>`: a running login wait.
- `sec:lvl:<ip>`: how many waits this IP has had in 24 h (15 min, 1 h, 24 h).
- `sec:acct:<kind>:<user>` / `sec:acct_lock:<kind>:<user>`: failures on one
  account from any IP (1 h window) and the 30-minute account lock.

Every function swallows Redis errors: callers fall back to the database.
"""
from __future__ import annotations

import logging
import time

import redis

from app.core.settings import settings

logger = logging.getLogger(__name__)

ALLOWED = "sec:allow"
LOCK = "sec:lock"
READY = "sec:ready"
PERMANENT = 4102444800            # 2100-01-01
FAIL_WINDOW_S = 15 * 60
COOLDOWN_STEPS_S = (15 * 60, 60 * 60, 24 * 3600)
LEVEL_WINDOW_S = 24 * 3600
ACCOUNT_WINDOW_S = 3600
ACCOUNT_LOCK_S = 30 * 60

_client: redis.Redis | None = None


def _redis() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True, socket_timeout=2)
    return _client


def is_ready() -> bool | None:
    try:
        return bool(_redis().exists(READY))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[IP GUARD] redis unavailable: %s", exc)
        return None


def load(allowed: dict[str, int], lock_on: bool) -> None:
    """allowed: ip -> expiry (unix seconds, PERMANENT for none)."""
    try:
        pipe = _redis().pipeline()
        pipe.delete(ALLOWED, LOCK)
        if allowed:
            pipe.zadd(ALLOWED, allowed)
        if lock_on:
            pipe.set(LOCK, "1")
        pipe.set(READY, "1")
        pipe.execute()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[IP GUARD] load failed: %s", exc)


def state() -> tuple[bool, set[str]] | None:
    """(lock is on, IPs on the list right now) or None when Redis is down."""
    try:
        pipe = _redis().pipeline()
        pipe.exists(LOCK)
        pipe.zrangebyscore(ALLOWED, int(time.time()), "+inf")
        lock, ips = pipe.execute()
        return bool(lock), set(ips)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[IP GUARD] read failed: %s", exc)
        return None


def add_allowed(ip: str, expires_at: int) -> None:
    try:
        _redis().zadd(ALLOWED, {ip: expires_at})
    except Exception as exc:  # noqa: BLE001
        logger.warning("[IP GUARD] write failed: %s", exc)


def remove_allowed(ip: str) -> None:
    try:
        _redis().zrem(ALLOWED, ip)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[IP GUARD] write failed: %s", exc)


def set_lock(on: bool) -> None:
    try:
        if on:
            _redis().set(LOCK, "1")
        else:
            _redis().delete(LOCK)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[IP GUARD] write failed: %s", exc)


def _incr(key: str, ttl: int) -> int:
    try:
        pipe = _redis().pipeline()
        pipe.incr(key)
        pipe.expire(key, ttl, nx=True)
        return int(pipe.execute()[0])
    except Exception as exc:  # noqa: BLE001
        logger.warning("[IP GUARD] counter failed: %s", exc)
        return 0


def _delete(*keys: str) -> None:
    try:
        _redis().delete(*keys)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[IP GUARD] delete failed: %s", exc)


def _pair(ip: str, kind: str, user: str) -> str:
    return f"{ip}:{kind}:{user[:100]}"


def pair_failure(ip: str, kind: str, user: str) -> int:
    return _incr(f"sec:pair:{_pair(ip, kind, user)}", FAIL_WINDOW_S)


def ip_failure(ip: str) -> int:
    return _incr(f"sec:ipf:{ip}", FAIL_WINDOW_S)


def clear_pair(ip: str, kind: str, user: str) -> None:
    _delete(f"sec:pair:{_pair(ip, kind, user)}")


def start_cooldown(ip: str, kind: str | None = None, user: str = "") -> int:
    """Start the next wait for this IP (account-specific when kind is given,
    otherwise IP-wide) and return its length in seconds."""
    level = _incr(f"sec:lvl:{ip}", LEVEL_WINDOW_S) or 1
    seconds = COOLDOWN_STEPS_S[min(level, len(COOLDOWN_STEPS_S)) - 1]
    key = f"sec:cool:p:{_pair(ip, kind, user)}" if kind else f"sec:cool:i:{ip}"
    try:
        _redis().set(key, "1", ex=seconds)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[IP GUARD] cooldown failed: %s", exc)
    _delete(f"sec:ipf:{ip}", *([f"sec:pair:{_pair(ip, kind, user)}"] if kind else []))
    return seconds


def cooldown_left(ip: str, kind: str, user: str) -> int:
    """Seconds this IP still has to wait to sign in as this account (0 = none)."""
    try:
        pipe = _redis().pipeline()
        pipe.ttl(f"sec:cool:p:{_pair(ip, kind, user)}")
        pipe.ttl(f"sec:cool:i:{ip}")
        return max(0, *[t for t in pipe.execute() if t and t > 0] or [0])
    except Exception:  # noqa: BLE001
        return 0


def clear_ip_waits(ip: str) -> None:
    """Forget every wait and count for an IP (it was just put on the admin list)."""
    try:
        r = _redis()
        keys = [k for pattern in (f"sec:cool:p:{ip}:*", f"sec:pair:{ip}:*") for k in r.scan_iter(pattern, count=200)]
        _delete(f"sec:cool:i:{ip}", f"sec:ipf:{ip}", f"sec:lvl:{ip}", *keys)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[IP GUARD] clear failed: %s", exc)


def account_failure(kind: str, user: str) -> int:
    return _incr(f"sec:acct:{kind}:{user}", ACCOUNT_WINDOW_S)


def clear_account(kind: str, user: str) -> None:
    _delete(f"sec:acct:{kind}:{user}")


def lock_account(kind: str, user: str) -> None:
    try:
        _redis().set(f"sec:acct_lock:{kind}:{user}", "1", ex=ACCOUNT_LOCK_S)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[IP GUARD] lock failed: %s", exc)


def account_locked(kind: str, user: str) -> bool:
    try:
        return bool(_redis().exists(f"sec:acct_lock:{kind}:{user}"))
    except Exception:  # noqa: BLE001
        return False
