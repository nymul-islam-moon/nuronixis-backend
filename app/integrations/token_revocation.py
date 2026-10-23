"""Revoked refresh-token ids, shared by every API process (S10).

A refresh token's `jti` is written here when it is rotated or logged out.
The key expires with the token itself, so the set never grows unbounded.
Sync client: called from core.auth inside sync request handlers.
"""
from __future__ import annotations

from datetime import datetime

import redis

from app.core.settings import settings

_PREFIX = "nuronixis:auth:revoked:"

_client: redis.Redis | None = None


def _redis() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(
            settings.REDIS_URL, decode_responses=True,
            socket_timeout=0.5, socket_connect_timeout=0.5,
        )
    return _client


def _ttl_seconds(expires_at: datetime) -> int:
    return max(1, int((expires_at - datetime.utcnow()).total_seconds()) + 60)


def claim(jti: str, expires_at: datetime) -> bool:
    """Mark `jti` revoked. True if this call revoked it, False if it was
    already revoked (another request rotated the same token first)."""
    return bool(_redis().set(f"{_PREFIX}{jti}", "1", nx=True, ex=_ttl_seconds(expires_at)))


def is_revoked(jti: str) -> bool:
    return bool(_redis().exists(f"{_PREFIX}{jti}"))
