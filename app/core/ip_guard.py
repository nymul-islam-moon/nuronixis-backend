"""N69 — admin IP lock.

While the lock is on, the admin API (`/api/admin/*`, `/api/auth/admin/*`) and
the API docs answer 403 to any IP that is not on the admin IP list. The list
and the on/off switch come from Redis (kept in sync by
modules.security.services.security_service) through a 5-second in-process
copy, so a change takes effect within seconds in every API process.
Nothing else is gated: the public site, page login, `/api/ops` token callers,
Meta's callbacks and the health check are never affected.
"""
from __future__ import annotations

import json
import time

from app.integrations import ip_guard_store as store

_GATED_PREFIXES = ("/api/admin", "/api/auth/admin", "/docs", "/redoc", "/openapi.json")
_TTL_S = 5.0
_cache = {"at": 0.0, "lock": False, "allowed": frozenset()}

BODY = json.dumps({
    "success": False,
    "message": "The admin area is not available from this network.",
    "data": None,
}).encode()


def _state() -> tuple[bool, frozenset]:
    now = time.monotonic()
    if now - _cache["at"] > _TTL_S:
        got = store.state()
        if got is not None:
            _cache.update(at=now, lock=got[0], allowed=frozenset(got[1]))
        else:
            _cache["at"] = now          # Redis down: keep the last known state
    return _cache["lock"], _cache["allowed"]


def invalidate() -> None:
    _cache["at"] = 0.0


def is_gated(path: str) -> bool:
    return path.startswith(_GATED_PREFIXES)


class AdminIpGateMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not is_gated(scope.get("path", "")):
            await self.app(scope, receive, send)
            return
        lock, allowed = _state()
        ip = (scope.get("client") or ("",))[0]
        if lock and ip not in allowed:
            await send({"type": "http.response.start", "status": 403,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(BODY)).encode())]})
            await send({"type": "http.response.body", "body": BODY})
            return
        await self.app(scope, receive, send)
