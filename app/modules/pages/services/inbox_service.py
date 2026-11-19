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
from app.modules.customers.services import flag_service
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


def get_chat(page: models.Page, psid: str, db: Session | None = None) -> dict:
    chat = live_inbox.get_chat(_connected(page), psid)
    if chat is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="This conversation is gone: customers disappear 24 hours after their last message.")
    out = _public(chat)
    if db is not None:
        out["rules"] = rules(db, page, psid, chat)
    return out


# ── rules the system put on a customer, shown at the top of their chat with Undo ──

def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() + "Z" if dt else None


def rules(db: Session, page: models.Page, psid: str, chat: dict | None = None) -> list[dict]:
    """Everything that stops or limits the bot for this customer now. Each can be undone by the owner."""
    out: list[dict] = []
    row = flag_service.active_for_psid(db, page.id, psid)
    if row is not None:
        if row.source == "handoff":
            out.append({"key": "waiting", "title": "Waiting for you",
                        "detail": "The bot handed this customer to you and does not answer them (order commands "
                                  "still work). It answers again when the wait ends or you press Undo.",
                        "until": _iso(row.ends_at)})
        elif row.source == "auto":
            out.append({"key": "restricted", "title": "Restricted",
                        "detail": "This customer sent many pointless messages, so the bot does not answer them.",
                        "until": None})
        else:
            out.append({"key": "flagged", "title": "Flagged by you",
                        "detail": "You flagged this customer: the bot does not answer them and their orders are "
                                  "refused.", "until": _iso(row.ends_at)})
    try:
        lvl = behavior.level(page.id, psid)
    except Exception:  # noqa: BLE001 — Redis trouble must not hide the chat
        lvl = "normal"
    if lvl == "noisy":
        out.append({"key": "behaviour", "title": "Slow replies",
                    "detail": "Many off-topic messages: the bot waits longer and answers more briefly.", "until": None})
    elif lvl == "abusive":
        out.append({"key": "behaviour", "title": "One reply a minute",
                    "detail": "Many abusive or off-topic messages: the bot answers at most once a minute, briefly.",
                    "until": None})
    silenced = (chat or {}).get("silenced_until")
    if silenced:
        out.append({"key": "paused", "title": "Bot paused",
                    "detail": "The bot is paused for this customer (by you, or for a minute after your reply).",
                    "until": datetime.utcfromtimestamp(silenced).isoformat() + "Z"})
    return out


RULE_KEYS = ("waiting", "flagged", "restricted", "behaviour", "paused")


def undo_rule(db: Session, page: models.Page, psid: str, key: str) -> dict:
    """The owner lifts one rule: the bot answers this customer normally again."""
    meta_id = _connected(page)
    if key not in RULE_KEYS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown rule.")
    if key in ("waiting", "flagged", "restricted"):
        flag_service.lift_for_psid(db, page.id, psid)
    elif key == "behaviour":
        behavior.forget(page.id, psid)            # score, pointless-message and bad-answer counts start over
    else:
        live_inbox.resume(meta_id, psid)
    return get_chat(page, psid, db)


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
