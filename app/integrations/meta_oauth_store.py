"""Short-lived Redis state for the "Connect Facebook Page" OAuth flow.

- meta_oauth_state:{state}       → {"page_id"}                       (600 s, single use)
- meta_oauth_select:{selection}  → {"page_id", "fb_user_id", "pages"} (600 s)

Page tokens inside a selection are encrypted with core.secret_box; nothing
here is ever logged.
"""
from __future__ import annotations

import json
import secrets

import redis

from app.core.settings import settings

STATE_TTL_SECONDS = 600
SELECTION_TTL_SECONDS = 600
_STATE_PREFIX = "meta_oauth_state:"
_SELECT_PREFIX = "meta_oauth_select:"

_client: redis.Redis | None = None


def _redis() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(
            settings.REDIS_URL, decode_responses=True,
            socket_timeout=2, socket_connect_timeout=2,
        )
    return _client


def create_state(page_id: str) -> str:
    state = secrets.token_urlsafe(32)
    _redis().set(f"{_STATE_PREFIX}{state}", json.dumps({"page_id": page_id}), ex=STATE_TTL_SECONDS)
    return state


def consume_state(state: str | None) -> dict | None:
    """Return and delete the state (GETDEL — a state works exactly once)."""
    if not state:
        return None
    raw = _redis().getdel(f"{_STATE_PREFIX}{state}")
    return json.loads(raw) if raw else None


def save_selection(page_id: str, fb_user_id: str, pages: list[dict],
                   businesses: list[dict] | None = None) -> str:
    selection_id = secrets.token_urlsafe(24)
    payload = {"page_id": page_id, "fb_user_id": fb_user_id, "pages": pages,
               "businesses": businesses or []}
    _redis().set(f"{_SELECT_PREFIX}{selection_id}", json.dumps(payload), ex=SELECTION_TTL_SECONDS)
    return selection_id


def get_selection(selection_id: str | None) -> dict | None:
    if not selection_id:
        return None
    raw = _redis().get(f"{_SELECT_PREFIX}{selection_id}")
    return json.loads(raw) if raw else None


def delete_selection(selection_id: str) -> None:
    _redis().delete(f"{_SELECT_PREFIX}{selection_id}")
