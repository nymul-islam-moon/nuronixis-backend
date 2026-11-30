"""Customers waiting for the Page owner ("Waiting for you").

When the bot cannot help (the customer wants to cancel or change an order, a refund or return, complains, wants
their data deleted or a person), the conversation goes to the owner: the customer gets one calm message and the
bot stays silent for them (order commands still work) until the owner replies, presses Done, or HANDOFF_HOURS
pass after the customer's last message (Meta's reply window). The wait never delays the customer afterwards.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.integrations import scheduler_state

from app import models
from app.modules.admin.services import notification_service
from app.modules.customers.repositories import flagged_customer_repo

HANDOFF_HOURS = 24                     # after the customer's last message (Meta's 24-hour reply window)
NOTICE_GAP = timedelta(hours=6)        # at most one "please wait" message per 6 hours


def _now() -> datetime:
    return datetime.utcnow()


def start(db: Session, page_id: uuid.UUID, psid: str, reason: str, last_message: str | None) -> bool:
    """The conversation goes to the owner. One row per customer: a second start only updates the last message.
    Returns True when a new wait started."""
    now = _now()
    text = (last_message or "").strip()[:300] or None
    row = flagged_customer_repo.get_active_for_psid(db, page_id, psid, now)
    if row is not None:
        row.last_message, row.last_message_at = text, now
        db.commit()
        return False
    old = flagged_customer_repo.get_for_psid(db, page_id, psid)       # an expired row: reuse the slot
    if old is not None:
        flagged_customer_repo.delete(db, old)
    flagged_customer_repo.add(db, models.FlaggedCustomer(
        page_id=page_id, psid=psid, flagged_at=now, ends_at=now + timedelta(hours=HANDOFF_HOURS),
        note=reason[:200], source="handoff", last_message=text, last_message_at=now,
        last_notice_at=now))     # the waiting message was just sent; the next one comes after 6 hours
    scheduler_state.mark_due_at(scheduler_state.CUSTOMER_DATA, now + timedelta(hours=HANDOFF_HOURS))
    notification_service.raise_notice(
        db, notification_service.page_owner(page_id), kind="customer_waiting", category="orders",
        severity="warning", label="Customer waiting", title="A customer is waiting for you",
        body=f"Last message: {text}" if text else "The bot handed the conversation to you.",
        link="/shop/waiting", page_id=page_id, dedupe_key=f"handoff:{psid}",
        details={"Why": reason[:200], "Last message": text,
                 "Bot silent until": (now + timedelta(hours=HANDOFF_HOURS)).strftime("%d %b %H:%M UTC")})
    return True


def active(db: Session, page_id: uuid.UUID, psid: str) -> models.FlaggedCustomer | None:
    return flagged_customer_repo.get_active_for_psid(db, page_id, psid, _now())


def is_waiting(db: Session, page_id: uuid.UUID, psid: str) -> bool:
    return active(db, page_id, psid) is not None


def message_seen(db: Session, page_id: uuid.UUID, psid: str, text: str | None) -> bool:
    """A waiting customer wrote again: remember it for the owner and say whether the "please wait" message may be
    sent now (once per 6 hours)."""
    row = active(db, page_id, psid)
    if row is None:
        return False
    row.last_message, row.last_message_at = (text or "").strip()[:300] or row.last_message, _now()
    row.ends_at = _now() + timedelta(hours=HANDOFF_HOURS)       # 24 hours from the customer's last message
    due = row.last_notice_at is None or _now() - row.last_notice_at >= NOTICE_GAP
    if due:
        row.last_notice_at = _now()
    db.commit()
    return due


def renew(db: Session, page_id: uuid.UUID, psid: str) -> None:
    """The customer wrote (any message): a wait lasts 24 hours from now."""
    row = active(db, page_id, psid)
    if row is not None:
        row.ends_at = _now() + timedelta(hours=HANDOFF_HOURS)
        db.commit()


def list_waiting(db: Session, page_id: uuid.UUID) -> list[models.FlaggedCustomer]:
    return flagged_customer_repo.list_handoffs(db, page_id, _now())


def waiting_psids(db: Session, page_id: uuid.UUID) -> set[str]:
    return {r.psid for r in list_waiting(db, page_id)}


def _finish(db: Session, page_id: uuid.UUID, row: models.FlaggedCustomer, how: str) -> None:
    psid = row.psid
    flagged_customer_repo.delete(db, row)
    notification_service.resolve(db, notification_service.page_owner(page_id), f"handoff:{psid}", how)


def finish(db: Session, page_id: uuid.UUID, handoff_id: uuid.UUID) -> bool:
    """Done (Waiting customers screen): the bot answers this customer again."""
    row = flagged_customer_repo.get(db, handoff_id, page_id)
    if row is None or row.source != "handoff":
        return False
    _finish(db, page_id, row, "Done")
    return True


def finish_for_psid(db: Session, page_id: uuid.UUID, psid: str, how: str = "Done") -> bool:
    """The owner answered the customer (or turned the rule off in Messages): the wait ends now."""
    row = active(db, page_id, psid)
    if row is None:
        return False
    _finish(db, page_id, row, how)
    return True


def erase(db: Session, page_id: uuid.UUID, psid: str) -> None:
    """The customer was deleted in Messages: no trace of a wait is left."""
    row = flagged_customer_repo.get_for_psid(db, page_id, psid)
    if row is not None:
        _finish(db, page_id, row, "Deleted")


def purge_expired(db: Session) -> int:
    return flagged_customer_repo.delete_expired(db, _now())


def next_end(db: Session):
    """The soonest end of a wait (None when there is none)."""
    return flagged_customer_repo.next_end(db)
