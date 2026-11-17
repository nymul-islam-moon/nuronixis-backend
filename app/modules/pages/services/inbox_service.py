"""The page owner's live Messages screen: who wrote, what was said, replying and pausing the bot.

Everything lives in the memory-only inbox (integrations/live_inbox.py), keyed by the Meta page id, and a
customer is gone 24 hours after their last message. Replying uses the Send API inside Meta's 24-hour window
only, and never a message tag, which is why a customer who is gone cannot be answered."""
from __future__ import annotations

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.integrations import live_inbox, meta_graph
from app.modules.pages.services import page_service

_NAMES_PER_LOOKUP = 5      # profiles (name and picture address) fetched from Meta per list call, so one screen refresh stays quick


def _connected(page: models.Page) -> str:
    if not (page.is_meta_connected and page.meta_page_id and page.meta_page_access_token):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="Connect your Facebook Page first.")
    return page.meta_page_id


def _label(psid: str, name: str | None) -> str:
    return name or f"Customer ••{psid[-4:]}"


def _public(item: dict) -> dict:
    return {**item, "label": _label(item["psid"], item.get("name"))}


def _fill_names(page: models.Page, customers: list[dict]) -> None:
    looked = 0
    for c in customers:
        if looked >= _NAMES_PER_LOOKUP:
            break
        if live_inbox.needs_name(page.meta_page_id, c["psid"]):
            looked += 1
            profile = meta_graph.get_customer_profile(c["psid"], page.meta_page_access_token)
            live_inbox.set_name(page.meta_page_id, c["psid"], profile["name"], profile["picture"])
            c["name"], c["picture"] = profile["name"], profile["picture"]


def list_customers(page: models.Page) -> list[dict]:
    meta_id = _connected(page)
    customers = live_inbox.list_customers(meta_id)
    _fill_names(page, customers)
    return [_public(c) for c in customers]


def get_chat(page: models.Page, psid: str) -> dict:
    chat = live_inbox.get_chat(_connected(page), psid)
    if chat is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="This conversation is gone: customers disappear 24 hours after their last message.")
    return _public(chat)


def reply(db: Session, page: models.Page, psid: str, text: str) -> dict:
    meta_id = _connected(page)
    if live_inbox.get_chat(meta_id, psid) is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="You can only reply within 24 hours of the customer's last message.")
    try:
        meta_graph.send_text_from_page(meta_id, page.meta_page_access_token, psid, text, record_as="owner_panel")
    except meta_graph.MetaTokenError as exc:
        page_service.mark_meta_disconnected(meta_id, meta_graph.describe_token_error(exc.code, exc.subcode), db=db)
        raise
    live_inbox.hold(meta_id, psid)            # the bot waits a minute after the owner's message
    return get_chat(page, psid)


# Meta shows "typing…" for about 20 seconds after one typing_on, so one signal every few seconds is enough.
TYPING_EVERY_SECONDS = 4
SEEN_EVERY_SECONDS = 10


def typing(page: models.Page, psid: str, on: bool) -> dict:
    """The owner is typing (on) or stopped (off) in the Messages screen: the customer sees Messenger's "typing…".
    Only inside the 24-hour window (the customer is still in the inbox). Best effort."""
    meta_id = _connected(page)
    if live_inbox.get_chat(meta_id, psid) is None:
        return {"sent": False}
    if on and not live_inbox.once_per(meta_id, psid, "typing", TYPING_EVERY_SECONDS):
        return {"sent": False}                # sent a moment ago: Meta still shows it
    action = "typing_on" if on else "typing_off"
    return {"sent": meta_graph.send_sender_action(meta_id, page.meta_page_access_token, psid, action)}


def mark_seen(page: models.Page, psid: str) -> dict:
    """The owner opened the conversation: the customer sees their messages as Seen, as in Messenger."""
    meta_id = _connected(page)
    if live_inbox.get_chat(meta_id, psid) is None or not live_inbox.once_per(meta_id, psid, "seen", SEEN_EVERY_SECONDS):
        return {"sent": False}
    return {"sent": meta_graph.send_sender_action(meta_id, page.meta_page_access_token, psid, "mark_seen")}


def pause(page: models.Page, psid: str, minutes: int) -> dict:
    meta_id = _connected(page)
    if not live_inbox.pause(meta_id, psid, minutes):
        get_chat(page, psid)                  # raises "gone"
    return get_chat(page, psid)


def resume(page: models.Page, psid: str) -> dict:
    meta_id = _connected(page)
    live_inbox.resume(meta_id, psid)
    return get_chat(page, psid)


def delete(page: models.Page, psid: str) -> None:
    live_inbox.delete_customer(_connected(page), psid)
