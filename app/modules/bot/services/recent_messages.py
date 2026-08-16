"""In-memory inbox of messages received via the webhook.

NOT persisted — cleared on restart. Newest appended last; capped to
MAX_RECENT so the list can't grow unbounded.

Housed inside the bot module because the messages come from Meta webhooks
that only the bot subsystem knows how to interpret. Other modules
(currently the /page/messages endpoint) read via list_for_meta_page().
"""
from typing import Optional


MAX_RECENT = 200
_MESSAGES: list[dict] = []


def add(record: dict) -> None:
    """Append one webhook message record; auto-trim to MAX_RECENT."""
    _MESSAGES.append(record)
    del _MESSAGES[:-MAX_RECENT]


def list_recent(limit: int = MAX_RECENT) -> list[dict]:
    return _MESSAGES[-limit:]


def list_for_meta_page(meta_page_id: str) -> list[dict]:
    return [m for m in _MESSAGES if m.get("page_id") == meta_page_id]


def count() -> int:
    return len(_MESSAGES)
