"""N68 — Redis side of brute-force protection.

- `sec:block` / `sec:allow`: sets of blocked and allowlisted IPs (the DB is the
  source of truth; these are the fast copy the request middleware reads).
- `sec:fail:<ip>`: failed logins from one IP (24 h window).
- `sec:acct:<kind>:<user>` / `sec:acct_lock:<kind>:<user>`: failures on one
  account from any IP (1 h window) and the 30-minute account lock.

Every function swallows Redis errors: callers fall back to the database.
"""
from __future__ import annotations

import logging

import redis

from app.core.settings import settings

logger = logging.getLogger(__name__)

BLOCKED = "sec:block"
ALLOWED = "sec:allow"
READY = "sec:ready"
IP_WINDOW_S = 24 * 3600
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


def load(blocked: list[str], allowed: list[str]) -> None:
    try:
        pipe = _redis().pipeline()
        pipe.delete(BLOCKED, ALLOWED)
        if blocked:
            pipe.sadd(BLOCKED, *blocked)
        if allowed:
            pipe.sadd(ALLOWED, *allowed)
        pipe.set(READY, "1")
        pipe.execute()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[IP GUARD] load failed: %s", exc)


def members() -> tuple[set[str], set[str]] | None:
    try:
        pipe = _redis().pipeline()
        pipe.smembers(BLOCKED)
        pipe.smembers(ALLOWED)
        blocked, allowed = pipe.execute()
        return set(blocked), set(allowed)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[IP GUARD] read failed: %s", exc)
        return None


def set_member(key: str, ip: str, present: bool) -> None:
    try:
        (_redis().sadd if present else _redis().srem)(key, ip)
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


def ip_failure(ip: str) -> int:
    return _incr(f"sec:fail:{ip}", IP_WINDOW_S)


def ip_failures(ip: str) -> int:
    try:
        return int(_redis().get(f"sec:fail:{ip}") or 0)
    except Exception:  # noqa: BLE001
        return 0


def clear_ip(ip: str) -> None:
    _delete(f"sec:fail:{ip}")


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
