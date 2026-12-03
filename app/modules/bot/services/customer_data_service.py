"""Bot-side part of erasing one customer's data (see customers/services/
customer_erasure.py, which coordinates the full erase)."""
from sqlalchemy.orm import Session

from app import models
from app.integrations import chat_memory, live_inbox, webhook_recent, wishlist_cache
from app.modules.bot.repositories import conversation_session_repo, webhook_event_repo

def erase_conversation_data(db: Session, page: models.Page, psid: str) -> dict:
    """Webhook audit rows, conversation session (incl. cart), and cart cache for (page, psid). Caller commits."""
    events = (webhook_event_repo.delete_for_sender(db, page.meta_page_id, psid)
              + webhook_recent.delete_for_sender(page.meta_page_id, psid)) if page.meta_page_id else 0
    sessions = conversation_session_repo.delete_for_psid(db, page.id, psid)
    wishlist_cache.invalidate(page.id, psid)
    chat_memory.clear(page.id, psid)
    if page.meta_page_id:
        live_inbox.delete_customer(page.meta_page_id, psid)
    return {"webhook_events": events, "sessions": sessions}
