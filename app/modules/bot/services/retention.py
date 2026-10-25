"""Retention of stored customer data in the bot.

Customer message text is not stored in the database at all: the bot's short memory
lives in memory only and expires by itself (integrations/chat_memory.py, TTL_HOURS).
What this sweep still does: after RETENTION_DAYS it deletes old webhook audit rows
(no message text) and the last shown search results of idle sessions.
"""
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.modules.bot.repositories import conversation_session_repo, webhook_event_repo

RETENTION_DAYS = 7


def sweep_message_retention(db: Session, now: datetime | None = None) -> dict:
    cutoff = (now or datetime.utcnow()) - timedelta(days=RETENTION_DAYS)
    events = webhook_event_repo.delete_created_before(db, cutoff)
    sessions = conversation_session_repo.clear_search_results_idle_since(db, cutoff)
    db.commit()
    return {"webhook_events_deleted": events, "sessions_cleared": sessions,
            "cutoff": cutoff.isoformat()}


def purge_page_events(db: Session, meta_page_id: str | None) -> int:
    """Delete one page's webhook audit rows now (page delete / hard wipe).
    Caller commits."""
    if not meta_page_id:
        return 0
    return webhook_event_repo.delete_for_page(db, meta_page_id)
