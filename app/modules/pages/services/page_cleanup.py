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

from app.integrations import page_data_purge
from app.modules.bot.services import conversation_log_service, retention


def purge_page_traces(db: Session, *, page_id: uuid.UUID, meta_page_id: str | None,
                      page_username: str | None) -> dict:
    """Delete the page's webhook events, log files and cached data. Commits."""
    events = retention.purge_page_events(db, meta_page_id)
    db.commit()
    log_sessions = conversation_log_service.remove_page_log_dir(page_username) if page_username else 0
    cache = page_data_purge.purge(page_id, meta_page_id)
    return {
        "webhook_events": events,
        "log_sessions": log_sessions,
        "redis_keys": cache["redis_keys"],
        "redis_error": cache["redis_error"],
    }
