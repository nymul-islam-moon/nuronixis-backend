"""File handshake with the host helper (scripts/ops/host_agent.py) — N50.

The app has no Docker access. The host helper runs from the server user's
crontab every minute and talks to the app only through files in logs/ops/:

  host_status.json      helper → app   Docker disk usage, containers, commits
  cleanup_request.json  app → helper   "please clean" + a random id
  cleanup_result.json   helper → app   outcome of the last request
  cleanup_history.jsonl helper → app   last cleanups

The request carries nothing but an id: the helper runs its own fixed command
list, so even a compromised app can only trigger that same safe cleanup.
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone

from app.core import log_portal

STATUS_FILE = "host_status.json"
REQUEST_FILE = "cleanup_request.json"
RESULT_FILE = "cleanup_result.json"
HISTORY_FILE = "cleanup_history.jsonl"
STALE_AFTER_SECONDS = 180


def _read_json(name: str) -> dict | None:
    try:
        return json.loads((log_portal.OPS_DIR / name).read_text())
    except (OSError, ValueError):
        return None


def _age_seconds(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        ts = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - ts).total_seconds()


def host_status() -> dict:
    """Latest host snapshot plus whether the helper is installed / alive."""
    data = _read_json(STATUS_FILE)
    if data is None:
        return {"agent": "not_installed", "age_seconds": None, "data": None}
    age = _age_seconds(data.get("generated_at"))
    state = "ok" if age is not None and age <= STALE_AFTER_SECONDS else "stale"
    return {"agent": state, "age_seconds": round(age) if age is not None else None, "data": data}


def cleanup_state() -> dict:
    request = _read_json(REQUEST_FILE)
    result = _read_json(RESULT_FILE)
    pending = bool(request) and (not result or result.get("id") != request.get("id"))
    return {"pending": pending, "request": request, "last_result": result, "history": history()}


def history(limit: int = 10) -> list[dict]:
    path = log_portal.OPS_DIR / HISTORY_FILE
    out = []
    try:
        lines = path.read_text().splitlines()[-limit:]
    except OSError:
        return out
    for line in reversed(lines):
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def request_cleanup() -> dict:
    """Write a cleanup request unless one is already waiting."""
    state = cleanup_state()
    if state["pending"]:
        return state["request"]
    log_portal.ensure_dirs()
    req = {"id": uuid.uuid4().hex, "requested_at": datetime.now(timezone.utc).isoformat()}
    path = log_portal.OPS_DIR / REQUEST_FILE
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(req))
    os.chmod(tmp, 0o666)
    os.replace(tmp, path)
    return req
