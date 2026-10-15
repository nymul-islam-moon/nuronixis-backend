"""N68 — refuse every request from a blocked IP before any work is done.

Reads the block list and allowlist from Redis (kept in sync by
modules.security.services.security_service) with a 5-second in-process copy,
so a block or unblock takes effect within seconds in every API process.
Meta's callbacks and the health check are never blocked.
"""
from __future__ import annotations

import json
import time

from app.integrations import ip_guard_store as store

_EXEMPT_PREFIXES = ("/webhook", "/api/meta/", "/health")
_TTL_S = 5.0
_cache = {"at": 0.0, "blocked": frozenset(), "allowed": frozenset()}

BODY = json.dumps({
    "success": False,
    "message": ("Access from your network has been blocked because of repeated failed sign-in "
                "attempts. Contact the administrator to unblock it."),
    "data": None,
}).encode()


def _lists() -> tuple[frozenset, frozenset]:
    now = time.monotonic()
    if now - _cache["at"] > _TTL_S:
        got = store.members()
        if got is not None:
            _cache.update(at=now, blocked=frozenset(got[0]), allowed=frozenset(got[1]))
        else:
            _cache["at"] = now          # Redis down: keep the last known lists
    return _cache["blocked"], _cache["allowed"]


def invalidate() -> None:
    _cache["at"] = 0.0


class IpBlockMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path", "").startswith(_EXEMPT_PREFIXES):
            await self.app(scope, receive, send)
            return
        ip = (scope.get("client") or ("",))[0]
        blocked, allowed = _lists()
        if ip and ip in blocked and ip not in allowed:
            await send({"type": "http.response.start", "status": 403,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(BODY)).encode())]})
            await send({"type": "http.response.body", "body": BODY})
            return
        await self.app(scope, receive, send)
