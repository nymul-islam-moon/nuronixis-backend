"""Per-customer chat session helpers shared by the bot: session recency, the products
last shown, and Meta's 24-hour messaging window. (The old intent classifier and its
caches were replaced by the AI engine in app/modules/bot/services/ai.)"""
from datetime import datetime, timedelta

from app import models
from app.modules.bot.repositories import conversation_session_repo

SESSION_TIMEOUT = timedelta(minutes=30)


def get_or_update_session(db, psid: str, page_id, intent: str | None) -> dict:
    """Track per-(psid, page) recency. page_id is the internal Page UUID.
    A session is NEW if none exists yet or the last message was more than
    SESSION_TIMEOUT ago — the caller uses this to decide between a full
    greeting and a brief mid-conversation one.

    Replies are always Bangla — no language preference stored."""
    row = conversation_session_repo.get_for_psid(db, psid, page_id)
    now = datetime.utcnow()
    is_new_session = not row or (now - row.last_message_at) > SESSION_TIMEOUT

    if row:
        if is_new_session:
            # Preserve the cart across session resets — it represents pending
            # purchase intent, not ephemeral conversation state. Only drop the
            # transient bits (last_search_results, budget preferences, etc.).
            _preserved_cart = (row.session_context or {}).get("cart") if row.session_context else None
            row.session_context = {"cart": _preserved_cart} if _preserved_cart else None
            row.last_search_results = None
        row.last_message_at = now
        row.last_intent = intent
    else:
        row = models.ConversationSession(
            psid=psid,
            page_id=page_id,
            last_message_at=now,
            last_intent=intent,
        )
        conversation_session_repo.add(db, row)
    db.commit()

    return {"is_new_session": is_new_session}


def set_last_search_results(db, psid: str, page_id, products: list[dict]):
    """Overwrite the session's last_search_results with the products just shown
    in a reply — read back by the AI engine as the "products shown" context, so
    "this one" / "the second one" / "show again" can be understood. Converts Decimal
    price fields to float so the list is JSONB-safe."""
    row = conversation_session_repo.get_for_psid(db, psid, page_id)
    if not row:
        return

    row.last_search_results = [
        {
            "id": p.get("id"),
            "product_name": p.get("product_name"),
            "category": p.get("category"),
            "price": float(p["price"]) if p.get("price") is not None else None,
            "discount_price": float(p["discount_price"]) if p.get("discount_price") is not None else None,
            "stock": p.get("stock"),
            "post_link": p.get("post_link"),
        }
        for p in products
    ]
    db.commit()


# ── Meta 24-hour messaging window (S4.M4) ─────────────────────────────────

META_24H_WINDOW = timedelta(hours=24)


def is_within_24h_window(db, psid: str, page_id) -> bool:
    """True if the customer sent a message to this page within the last 24 h
    (Meta's messaging window rule). Uses ConversationSession.last_message_at,
    which is bumped on every INBOUND customer message and never on outbound.
    Returns False if we have no record of the customer messaging yet."""
    row = conversation_session_repo.get_for_psid(db, psid, page_id)
    if not row or not row.last_message_at:
        return False
    return (datetime.utcnow() - row.last_message_at) <= META_24H_WINDOW


def meta_window_remaining_seconds(db, psid: str, page_id) -> int | None:
    """S8.M11 — how many seconds are left in the Meta 24-h messaging window
    for this (page, psid). None = we've never seen an inbound from them."""
    row = conversation_session_repo.get_for_psid(db, psid, page_id)
    if not row or not row.last_message_at:
        return None
    close_at = row.last_message_at + META_24H_WINDOW
    return int((close_at - datetime.utcnow()).total_seconds())
