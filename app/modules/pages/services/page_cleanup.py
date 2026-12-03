"""Everything a page leaves outside the cascading database tables.

The page's rows (products, orders, sessions, ...) go with the page row by foreign
key cascade. These do not, so they are removed explicitly:
  - webhook_events (customer message text; keyed by Meta page id, no foreign key),
  - the per-customer conversation log files,
  - the page's Redis keys and in-process caches.
"""
from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app.integrations import chat_memory, live_inbox, page_data_purge
from app.modules.bot.services import retention


def purge_page_traces(db: Session, *, page_id: uuid.UUID, meta_page_id: str | None,
                      page_username: str | None) -> dict:
    """Delete the page's webhook events and cached data. Commits."""
    events = retention.purge_page_events(db, meta_page_id)
    db.commit()
    cache = page_data_purge.purge(page_id, meta_page_id)
    try:
        chat_memory.purge_page(page_id)
        if meta_page_id:
            live_inbox.purge_page(meta_page_id)
    except Exception as exc:  # noqa: BLE001
        cache["redis_error"] = cache["redis_error"] or type(exc).__name__
    return {
        "webhook_events": events,
        "redis_keys": cache["redis_keys"],
        "redis_error": cache["redis_error"],
    }
