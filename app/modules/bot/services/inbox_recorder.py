"""Feeds the page owner's live Messages screen (integrations/live_inbox.py) from the three places a message
passes: the webhook (what a customer wrote), the Send API (what the bot answered) and message echoes (what a
person on the Page wrote in Messenger). Everything is keyed by the Meta page id and never raises."""
from __future__ import annotations

from app.core.settings import settings
from app.integrations import live_inbox


def _text_of(message: dict) -> str:
    return message.get("text") or ("[attachment]" if message.get("attachments") else "")


def record_customer(meta_page_id: str, event: dict) -> None:
    """A customer's message, as Meta delivered it."""
    psid = (event.get("sender") or {}).get("id")
    message = event.get("message") or {}
    if psid and not message.get("is_echo"):
        live_inbox.add_message(meta_page_id, psid, "customer", _text_of(message), mid=message.get("mid"))


def record_bot_reply(meta_page_id: str, psid: str, text: str, mid: str | None = None) -> None:
    """A reply the bot (or a notice the app) sent to the customer."""
    live_inbox.add_message(meta_page_id, psid, "auto", text, mid=mid)


def record_echo(meta_page_id: str, event: dict) -> str | None:
    """A message sent FROM the Page. Our own sends are already recorded when we send them, so only a
    person typing in Messenger or Business Suite (a message not sent by this app) is added, as
    "owner_messenger". Returns the customer's id when the owner wrote, else None."""
    message = event.get("message") or {}
    app_id = message.get("app_id")
    if app_id and settings.META_APP_ID and str(app_id) == str(settings.META_APP_ID):
        return None
    psid = (event.get("recipient") or {}).get("id")
    if not psid:
        return None
    live_inbox.add_message(meta_page_id, psid, "owner_messenger", _text_of(message), mid=message.get("mid"))
    live_inbox.hold(meta_page_id, psid)           # Stop replies: the bot is silent 10 minutes after the owner's message
    return psid
