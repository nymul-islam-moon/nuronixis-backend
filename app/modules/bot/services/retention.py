"""Retention of stored customer data in the bot.

Everything about a customer ends 24 hours after their last message: the Messages screen and the bot's
memory expire by themselves (memory-only Redis, integrations/chat_memory.py TTL_HOURS); the webhook records
(which hold the message text) and sessions are deleted by the hourly Customer data cleanup
(services/customer_cleanup.py). This module removes one Page's records at once.
"""
from sqlalchemy.orm import Session

from app.integrations import webhook_recent
from app.modules.bot.repositories import webhook_event_repo


def purge_page_events(db: Session, meta_page_id: str | None) -> int:
    """Delete one page's webhook audit rows now (page delete / hard wipe).
    Caller commits."""
    if not meta_page_id:
        return 0
    return webhook_event_repo.delete_for_page(db, meta_page_id) + webhook_recent.delete_for_page(meta_page_id)
