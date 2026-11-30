"""Customer data cleanup (Console → System → Schedulers → Automatic, every hour).

Meta lets a Page reply to a customer only within 24 hours of the customer's last message, so nothing about a
customer is kept longer than that (orders are business records and stay). The Messages screen, the bot's memory,
the Stop-replies hold and the Slow-replies state expire by themselves in Redis at that moment; this job removes
what lives in the database: the conversation session (cart, last shown products), the webhook records (which hold
the message text) and ended waits. A customer who wrote within the last 24 hours is never touched: the Messages
screen's last-message time is checked first.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.integrations import chat_memory, live_inbox, webhook_recent, wishlist_cache
from app.modules.bot.repositories import conversation_session_repo, webhook_event_repo
from app.modules.bot.services import tester_context
from app.modules.customers.services import waiting_service
from app.modules.pages.services import page_service

KEEP_HOURS = chat_memory.TTL_HOURS        # 24 hours after the customer's last message


def run(db: Session, options: dict | None = None) -> dict:
    now = datetime.utcnow()
    cutoff = now - timedelta(hours=KEEP_HOURS)
    sessions = skipped = 0
    meta_ids: dict = {}
    for page_id, psid in conversation_session_repo.list_idle_since(db, cutoff, tester_context.TEST_PSID_PREFIX):
        if page_id not in meta_ids:
            page = page_service.get_page(db, page_id)
            meta_ids[page_id] = page.meta_page_id if page else None
        meta_id = meta_ids[page_id]
        last = live_inbox.last_customer_at(meta_id, psid) if meta_id else None
        if last is not None and last > cutoff.timestamp():
            skipped += 1                          # wrote within 24 hours (e.g. only commands): keep
            continue
        sessions += conversation_session_repo.delete_for_psid(db, page_id, psid)
        wishlist_cache.invalidate(page_id, psid)
    events = webhook_event_repo.delete_created_before(db, cutoff) + webhook_recent.delete_older_than(cutoff.timestamp())
    waits = waiting_service.purge_expired(db)          # the caller (Maintenance) commits once for every step
    return {"customers_cleared": sessions, "webhook_records_deleted": events, "ended_waits_deleted": waits,
            "kept_still_active": skipped}


def next_due(db: Session) -> datetime | None:
    """When this cleanup next has something to delete: 24 hours after the oldest session or webhook record, or
    when the soonest wait ends. None when there is nothing at all."""
    keep = timedelta(hours=KEEP_HOURS)
    times = [t + keep for t in (conversation_session_repo.oldest_message_at(db, tester_context.TEST_PSID_PREFIX, False),
                                webhook_event_repo.oldest_created_at(db)) if t is not None]
    wait_end = waiting_service.next_end(db)
    if wait_end is not None:
        times.append(wait_end)
    return min(times) if times else None
