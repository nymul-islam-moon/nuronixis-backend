"""Request id + access line for every API request (N50).

Pure ASGI middleware (not BaseHTTPMiddleware) so it also sees requests that
end in an unhandled exception. Each request gets a short id that is:
  - returned to the client as `X-Request-ID`,
  - stamped on every log line written while the request runs,
  - written into the backend access line (method, path, status, duration).
The query string is never logged — it can carry tokens.
"""
from __future__ import annotations

import logging
import time
import uuid

from app.core import log_portal

logger = logging.getLogger("app.unhandled")

_SKIP_PATHS = {"/health"}


class RequestContextMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        rid = uuid.uuid4().hex[:12]
        token = log_portal.request_id_var.set(rid)
        start = time.perf_counter()
        status_holder = {"status": 500}

        async def _send(message):
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                headers = list(message.get("headers") or [])
                headers.append((b"x-request-id", rid.encode()))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, _send)
        except Exception:
            # Logged here, while the request id is still set, so the error
            # tracker links the traceback to this request. The global handler
            # then turns it into the 500 response.
            logger.exception("Unhandled error on %s %s", scope.get("method"), scope.get("path"))
            raise
        finally:
            path = scope.get("path", "")
            if path not in _SKIP_PATHS:
                status = status_holder["status"]
                client = scope.get("client") or ("", 0)
                headers = dict(scope.get("headers") or [])
                ip = (headers.get(b"x-real-ip") or b"").decode() or client[0]
                log_portal.write_system("backend", {
                    "type": "access",
                    "level": "error" if status >= 500 else ("warning" if status >= 400 else "info"),
                    "method": scope.get("method"),
                    "path": path,
                    "status": status,
                    "duration_ms": round((time.perf_counter() - start) * 1000, 1),
                    "ip": ip,
                })
            log_portal.request_id_var.reset(token)
