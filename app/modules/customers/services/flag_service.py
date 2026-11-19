"""The Page owner's "fake-order creator" flag.

Per Page, per customer, for the number of days the owner chooses. While a flag is
active the bot (and the AI) stay silent for that Messenger ID, the owner answers
by hand in the Page inbox, and an order form that uses a flagged phone number
creates no order — the new Messenger ID is flagged for the remaining days.

Only what is needed is stored (see models.FlaggedCustomer); phone numbers are
kept as keyed hashes. Everything is erased when the days end or the owner
unflags. A flag never leaves its Page.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import uuid
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app import models
from app.core.settings import settings
from app.modules.admin.services import notification_service
from app.modules.customers.repositories import flagged_customer_repo, orders_repo

MIN_DAYS, MAX_DAYS = 1, 365

# Automatic restriction of customers who waste AI tokens.
WASTE_LIMIT = 5                        # pointless messages (in a 3-day window) before a customer is restricted
AUTO_LIMIT = 20                        # restricted customers a Page can hold; none are added when it is full
NOTICE_GAP = timedelta(hours=6)        # at most one static message to a restricted customer per 6 hours
HANDOFF_HOURS = 24                     # a customer waits for an expert at most this long (Meta's reply window)
NO_END = datetime(9999, 12, 31)        # an automatic restriction ends only when the owner deletes the row
_DIGITS = re.compile(r"\D")


def psid_of_flag(db: Session, flag_id: uuid.UUID, page_id: uuid.UUID) -> str | None:
    """Messenger id of the flagged customer, or None."""
    row = flagged_customer_repo.get(db, flag_id, page_id)
    return row.psid if row is not None else None


class FlagError(ValueError):
    pass


def normalize_phone(raw: str | None) -> str | None:
    """Digits only, Bangladesh country code removed: +880 17.. / 8801.. -> 01.."""
    digits = _DIGITS.sub("", raw or "")
    if digits.startswith("880") and len(digits) >= 13:
        digits = "0" + digits[3:]
    elif digits.startswith("88") and len(digits) == 13:
        digits = digits[2:]
    return digits[-11:] if len(digits) >= 10 else None


def phone_hash(raw: str | None) -> str | None:
    phone = normalize_phone(raw)
    if phone is None:
        return None
    return hmac.new(settings.SECRET_KEY.encode(), phone.encode(), hashlib.sha256).hexdigest()


def _now() -> datetime:
    return datetime.utcnow()


def _address_of(group: models.OrderGroup) -> str:
    parts = [group.street_address, group.union_area, group.upazila, group.district, group.post_code, group.landmark]
    return ", ".join(p for p in parts if p and str(p).strip())


def flag(db: Session, page_id: uuid.UUID, *, days: int, note: str | None, order_id: uuid.UUID | None = None,
         psid: str | None = None) -> models.FlaggedCustomer:
    """Flag a customer from one of the Page's orders (copies name, phones and
    address from it) or, for someone who never ordered, by Messenger ID."""
    if not MIN_DAYS <= int(days) <= MAX_DAYS:
        raise FlagError(f"days must be between {MIN_DAYS} and {MAX_DAYS}")
    fields: dict = {}
    if order_id is not None:
        section = orders_repo.get_order_by_id(db, order_id)
        group = section.group if section is not None else None
        if group is None or group.page_id != page_id:
            raise FlagError("order not found")
        psid = group.psid
        fields = {
            "customer_name": group.customer_name,
            "phone_hash": phone_hash(group.customer_phone),
            "payer_phone_hash": phone_hash(group.payment_phone),
            "phone_last4": (normalize_phone(group.customer_phone) or "")[-4:] or None,
            "address": _address_of(group) or None,
        }
    if not psid:
        raise FlagError("an order or a customer id is required")

    ends_at = _now() + timedelta(days=int(days))
    row = flagged_customer_repo.get_for_psid(db, page_id, psid)
    if row is None:
        row = models.FlaggedCustomer(page_id=page_id, psid=psid)
    row.flagged_at = _now()
    row.ends_at = ends_at
    row.source = "owner"
    row.note = (note or "").strip()[:200] or None
    for k, v in fields.items():
        setattr(row, k, v)
    return flagged_customer_repo.add(db, row)


def is_flagged(db: Session, page_id: uuid.UUID, psid: str, *, count: bool = True) -> bool:
    """True while this Messenger ID is flagged on this Page. Counts the blocked message."""
    row = flagged_customer_repo.get_active_for_psid(db, page_id, psid, _now())
    if row is None or row.source == "handoff":     # a waiting customer is not blocked: checkout keeps working
        return False
    if count:
        flagged_customer_repo.count_attempt(db, row, _now())
    return True


def block_order_form(db: Session, page_id: uuid.UUID, psid: str, phones: list[str | None],
                     customer_name: str | None = None) -> bool:
    """An order form arrived. When one of its phone numbers belongs to an active
    flag on this Page, count the attempt, flag this (new) Messenger ID for the
    remaining days and return True: the caller creates no order and stays silent."""
    hashes = [h for h in (phone_hash(p) for p in phones) if h]
    source = flagged_customer_repo.get_active_by_phone_hashes(db, page_id, hashes, _now())
    if source is None:
        return False
    flagged_customer_repo.count_attempt(db, source, _now())
    if source.psid != psid and flagged_customer_repo.get_for_psid(db, page_id, psid) is None:
        flagged_customer_repo.add(db, models.FlaggedCustomer(
            page_id=page_id, psid=psid, customer_name=customer_name or source.customer_name,
            phone_hash=source.phone_hash, payer_phone_hash=source.payer_phone_hash,
            phone_last4=source.phone_last4, address=source.address,
            note="Same phone number as a flagged customer", flagged_at=_now(), ends_at=source.ends_at,
            blocked_attempts=1, last_blocked_at=_now(),
        ))
    return True


def auto_count(db: Session, page_id: uuid.UUID) -> int:
    return flagged_customer_repo.count_auto(db, page_id, _now())


def auto_restrict(db: Session, page_id: uuid.UUID, psid: str, customer_name: str | None = None) -> bool:
    """Restrict a customer who sent too many pointless messages: the bot stays silent for them until the owner
    deletes the row. Does nothing (False) when the Page's list is full or the customer is already restricted."""
    if flagged_customer_repo.get_active_for_psid(db, page_id, psid, _now()) is not None:
        return False
    if auto_count(db, page_id) >= AUTO_LIMIT:
        return False
    flagged_customer_repo.add(db, models.FlaggedCustomer(
        page_id=page_id, psid=psid, customer_name=customer_name, flagged_at=_now(), ends_at=NO_END,
        note=f"{WASTE_LIMIT} pointless messages", source="auto"))
    return True


def notice_due(db: Session, page_id: uuid.UUID, psid: str) -> bool:
    """True when this restricted customer may get the static message now (never for an owner flag);
    stamps the time so it is sent at most once per NOTICE_GAP."""
    row = flagged_customer_repo.get_active_for_psid(db, page_id, psid, _now())
    if row is None or row.source != "auto":
        return False
    if row.last_notice_at is not None and _now() - row.last_notice_at < NOTICE_GAP:
        return False
    flagged_customer_repo.mark_notice(db, row, _now())
    return True


# ── customers waiting for an expert ──────────────────────────────────────────

def start_handoff(db: Session, page_id: uuid.UUID, psid: str, reason: str, last_message: str | None) -> bool:
    """The conversation goes to an expert: the bot stops answering this customer (checkout still works) for up
    to 24 hours or until the owner presses Done. One row per customer: a second handoff only updates the last
    message. Returns True when a new wait started; an owner flag or a restriction is left alone (False)."""
    now = _now()
    text = (last_message or "").strip()[:300] or None
    row = flagged_customer_repo.get_active_for_psid(db, page_id, psid, now)
    if row is not None:
        if row.source == "handoff":
            row.last_message, row.last_message_at = text, now
            db.commit()
        return False
    old = flagged_customer_repo.get_for_psid(db, page_id, psid)       # an expired row of any kind: reuse it
    if old is not None:
        flagged_customer_repo.delete(db, old)
    flagged_customer_repo.add(db, models.FlaggedCustomer(
        page_id=page_id, psid=psid, flagged_at=now, ends_at=now + timedelta(hours=HANDOFF_HOURS),
        note=reason[:200], source="handoff", last_message=text, last_message_at=now,
        last_notice_at=now))     # the waiting message was just sent; the next static one comes after 6 hours
    notification_service.raise_notice(
        db, notification_service.page_owner(page_id), kind="customer_waiting", category="orders",
        severity="warning", label="Customer waiting", title="A customer is waiting for you",
        body=f"Last message: {text}" if text else "The bot handed the conversation to you.",
        link="/shop/waiting", page_id=page_id, dedupe_key=f"handoff:{psid}",
        details={"Why": reason[:200], "Last message": text,
                 "Bot silent until": (now + timedelta(hours=HANDOFF_HOURS)).strftime("%d %b %H:%M UTC")})
    return True


def handoff_active(db: Session, page_id: uuid.UUID, psid: str) -> bool:
    row = flagged_customer_repo.get_active_for_psid(db, page_id, psid, _now())
    return row is not None and row.source == "handoff"


def handoff_message_seen(db: Session, page_id: uuid.UUID, psid: str, text: str | None) -> bool:
    """A waiting customer wrote again: remember it for the owner and say whether the static "please wait"
    message may be sent now (once per 6 hours)."""
    row = flagged_customer_repo.get_active_for_psid(db, page_id, psid, _now())
    if row is None or row.source != "handoff":
        return False
    row.last_message, row.last_message_at = (text or "").strip()[:300] or row.last_message, _now()
    due = row.last_notice_at is None or _now() - row.last_notice_at >= NOTICE_GAP
    if due:
        row.last_notice_at = _now()
    db.commit()
    return due


def list_handoffs(db: Session, page_id: uuid.UUID) -> list[models.FlaggedCustomer]:
    return flagged_customer_repo.list_handoffs(db, page_id, _now())


def finish_handoff(db: Session, page_id: uuid.UUID, handoff_id: uuid.UUID) -> bool:
    """Done: the bot answers this customer again."""
    row = flagged_customer_repo.get(db, handoff_id, page_id)
    if row is None or row.source != "handoff":
        return False
    psid = row.psid
    flagged_customer_repo.delete(db, row)
    notification_service.resolve(db, notification_service.page_owner(page_id), f"handoff:{psid}", "Done")
    return True


def active_for_psid(db: Session, page_id: uuid.UUID, psid: str) -> models.FlaggedCustomer | None:
    """The rule on this customer now (an owner flag, a restriction or a wait for an expert), or None."""
    return flagged_customer_repo.get_active_for_psid(db, page_id, psid, _now())


def lift_for_psid(db: Session, page_id: uuid.UUID, psid: str) -> bool:
    """The owner pressed Undo in Messages: the flag, restriction or wait ends now and the bot answers again."""
    row = flagged_customer_repo.get_active_for_psid(db, page_id, psid, _now())
    if row is None:
        return False
    if row.source == "handoff":
        return finish_handoff(db, page_id, row.id)
    flagged_customer_repo.delete(db, row)
    return True


def list_active(db: Session, page_id: uuid.UUID) -> list[models.FlaggedCustomer]:
    return flagged_customer_repo.list_active(db, page_id, _now())


def unflag(db: Session, page_id: uuid.UUID, flag_id: uuid.UUID) -> bool:
    row = flagged_customer_repo.get(db, flag_id, page_id)
    if row is None:
        return False
    flagged_customer_repo.delete(db, row)
    return True


def purge_expired(db: Session) -> int:
    return flagged_customer_repo.delete_expired(db, _now())

