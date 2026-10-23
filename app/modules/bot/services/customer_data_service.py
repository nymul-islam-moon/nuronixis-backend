"""Bot-side part of erasing one customer's data (see customers/services/
customer_erasure.py, which coordinates the full erase)."""
from sqlalchemy.orm import Session

from app import models
from app.integrations import wishlist_cache
from app.modules.bot.repositories import conversation_session_repo, webhook_event_repo
from app.modules.bot.services import conversation_log_service

def erase_conversation_data(db: Session, page: models.Page, psid: str) -> dict:
    """Webhook audit rows, conversation session (incl. cart), cart cache and
    the optional conversation log for (page, psid). Caller commits."""
    events = webhook_event_repo.delete_for_sender(db, page.meta_page_id, psid) if page.meta_page_id else 0
    sessions = conversation_session_repo.delete_for_psid(db, psid, page.id)
    wishlist_cache.invalidate(page.id, psid)
    page_username = page.page_username or page.page_name or str(page.id)
    log_deleted = conversation_log_service.delete_psid_log(page_username, psid)
    return {"webhook_events": events, "sessions": sessions, "conversation_log": log_deleted}
