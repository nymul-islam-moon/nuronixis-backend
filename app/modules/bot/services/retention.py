"""Message-text retention.

Customer message text is kept in one place only: `conversation_sessions.recent_turns`
(short context for the next reply). The webhook audit rows hold no text. The text is not
needed after a conversation goes quiet, and the Privacy Policy promises it is not kept,
so this sweep clears it after MESSAGE_RETENTION_DAYS (default 7) and deletes old audit rows.
"""
import os
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.modules.bot.repositories import conversation_session_repo, webhook_event_repo


def retention_days() -> int:
    try:
        days = int(os.getenv("MESSAGE_RETENTION_DAYS", "7"))
    except ValueError:
        days = 7
    return max(days, 1)


def sweep_message_retention(db: Session, now: datetime | None = None) -> dict:
    cutoff = (now or datetime.utcnow()) - timedelta(days=retention_days())
    events = webhook_event_repo.delete_created_before(db, cutoff)
    sessions = conversation_session_repo.clear_message_text_idle_since(db, cutoff)
    db.commit()
    return {"webhook_events_deleted": events, "sessions_cleared": sessions,
            "cutoff": cutoff.isoformat()}


def purge_page_events(db: Session, meta_page_id: str | None) -> int:
    """Delete one page's webhook audit rows now (page delete / hard wipe).
    Caller commits."""
    if not meta_page_id:
        return 0
    return webhook_event_repo.delete_for_page(db, meta_page_id)
