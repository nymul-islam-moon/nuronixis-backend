"""Dev-only system log — JSONL to backend/logs/system.log.

REMOVAL: delete this file, delete the middleware line + import in main.py,
then `grep -rln 'SYSTEM_LOG' backend/app/ | xargs sed -i '/SYSTEM_LOG/d'`.
"""
import json
import os
import time
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

_LOG_PATH = Path(__file__).parent.parent / "logs" / "system.log"
_LOCK = threading.Lock()
_SKIP_PATHS = {"/health"}


def _ensure_dir():
    _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)


def system_log(kind: str, **fields: Any) -> None:
    _ensure_dir()
    row = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "kind": kind, **fields}
    line = json.dumps(row, default=str, ensure_ascii=False)
    with _LOCK:
        with _LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")


def _actor_from_headers(request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer "):
        return "authenticated"
    return "anonymous"


class SystemLogMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: ASGIApp):
        super().__init__(app)

    async def dispatch(self, request, call_next):
        path = request.url.path
        method = request.method
        if path in _SKIP_PATHS or (path == "/webhook" and method == "GET"):
            return await call_next(request)

        started = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        finally:
            ms = int((time.perf_counter() - started) * 1000)
            try:
                system_log(
                    "api",
                    method=method,
                    path=path,
                    status=status_code,
                    ms=ms,
                    actor=_actor_from_headers(request),
                    ip=request.client.host if request.client else None,
                )
            except Exception:
                pass
