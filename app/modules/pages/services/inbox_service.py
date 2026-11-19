"""The page owner's live Messages screen: who wrote, what was said, replying and pausing the bot.

Everything lives in the memory-only inbox (integrations/live_inbox.py), keyed by the Meta page id, and a
customer is gone 24 hours after their last message. Replying uses the Send API inside Meta's 24-hour window
only, and never a message tag, which is why a customer who is gone cannot be answered."""
from __future__ import annotations

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from datetime import datetime

from app import models
from app.integrations import customer_behavior as behavior
from app.integrations import live_inbox, meta_graph
from app.modules.bot.services import combiner, customer_data_service
from app.modules.customers.services import waiting_service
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


def list_customers(page: models.Page, db: Session | None = None) -> list[dict]:
    meta_id = _connected(page)
    customers = live_inbox.list_customers(meta_id)
    _fill_names(page, customers)
    if db is not None:
        active_rules(db, page, customers)
    return [_public(c) for c in customers]


def get_chat(page: models.Page, psid: str, db: Session | None = None) -> dict:
    chat = live_inbox.get_chat(_connected(page), psid)
    if chat is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="This conversation is gone: customers disappear 24 hours after their last message.")
    out = _public(chat)
    if db is not None:
        out["rules"] = rules(db, page, psid, chat)
    return out


# ── the rules on a customer: shown in Messages, each with an on/off switch ──
#   slow     Slow replies: noisy customers are answered later (15 min x 3 per step)
#   stop     Stop replies: the bot is silent 10 minutes after the owner's last message
#   waiting  Waiting for you: the bot holds until the owner replies (it cannot help with this request)

RULE_KEYS = ("slow", "stop", "waiting")

_WAIT_REASONS = {
    "contact_page": "asked for something the bot cannot do (cancel or change an order, refund, return, a person)",
    "complaint": "complained",
}


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() + "Z" if dt else None


def _ts(seconds: float | None) -> str | None:
    return datetime.utcfromtimestamp(seconds).isoformat() + "Z" if seconds else None


def _slow_state(page: models.Page, psid: str) -> dict:
    try:
        return behavior.state(page.id, psid)
    except Exception:  # noqa: BLE001 — Redis trouble must not hide the chat
        return {"step": 0, "delay_minutes": 0, "reason": None, "by_owner": False}


def rules(db: Session, page: models.Page, psid: str, chat: dict | None = None) -> list[dict]:
    """All three rules for this customer, on or off, with why and until when."""
    slow = _slow_state(page, psid)
    stop_until = (chat or {}).get("silenced_until")
    wait = waiting_service.active(db, page.id, psid)
    return [
        {"key": "slow", "title": "Slow replies", "on": slow["step"] > 0, "auto": not slow["by_owner"],
         "step": slow["step"], "delay_minutes": slow["delay_minutes"],
         "reason": slow["reason"], "until": None,
         "detail": "The bot answers this customer later: 15 min, then x3 each step (45 min, 2 h 15, 6 h 45, "
                   "20 h 15 at most)."},
        {"key": "stop", "title": "Stop replies", "on": bool(stop_until), "auto": True,
         "reason": "you are writing to this customer" if stop_until else None, "until": _ts(stop_until),
         "detail": "The bot is silent for 10 minutes after your last message to this customer."},
        {"key": "waiting", "title": "Waiting for you", "on": wait is not None, "auto": True,
         "reason": _WAIT_REASONS.get(wait.note or "", "the bot could not help") if wait else None,
         "until": _iso(wait.ends_at) if wait else None,
         "detail": "The bot could not help with this request and holds until you reply (at most 24 hours)."},
    ]


def active_rules(db: Session, page: models.Page, customers: list[dict]) -> None:
    """Fill each customer of the list with the keys of the rules that are on (for the badges)."""
    waiting = waiting_service.waiting_psids(db, page.id)
    for c in customers:
        on = []
        if _slow_state(page, c["psid"])["step"] > 0:
            on.append("slow")
        if c.get("silenced_until"):
            on.append("stop")
        if c["psid"] in waiting:
            on.append("waiting")
        c["rules_on"] = on


def set_rule(db: Session, page: models.Page, psid: str, key: str, on: bool) -> dict:
    """The owner switches one rule on or off for this customer."""
    meta_id = _connected(page)
    if key not in RULE_KEYS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown rule.")
    if key == "slow":
        behavior.set_slow(page.id, psid, on)
    elif key == "stop":
        if on:
            live_inbox.hold(meta_id, psid)
        else:
            live_inbox.resume(meta_id, psid)
    elif on:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Waiting for you starts by itself when the bot cannot help; it can only be ended.")
    else:
        waiting_service.finish_for_psid(db, page.id, psid)
    return get_chat(page, psid, db)


def owner_wrote(db: Session, page_id, psid: str) -> None:
    """The owner answered the customer (panel, Messenger or Business Suite): their wait ends."""
    waiting_service.finish_for_psid(db, page_id, psid, "Answered")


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
    live_inbox.hold(meta_id, psid)            # Stop replies: the bot is silent 10 minutes after the owner's message
    owner_wrote(db, page.id, psid)            # the owner answered: a wait ends
    return get_chat(page, psid, db)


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


def delete(db: Session, page: models.Page, psid: str) -> None:
    """Delete everything about this customer except their orders: messages, chat memory, cart and session, the
    rules on them and any wait. Their next message starts as a brand-new customer."""
    meta_id = _connected(page)
    customer_data_service.erase_conversation_data(db, page, psid)     # inbox, chat memory, session, cart
    db.commit()
    waiting_service.erase(db, page.id, psid)
    try:
        behavior.forget(page.id, psid)
        combiner.forget(meta_id, psid)
    except Exception:  # noqa: BLE001 — Redis keys expire on their own
        pass
