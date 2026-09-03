"""S8.C6 — order-checkout helpers used by messenger.py. Cart / CartItem paths
removed; orders now key on (page_id, psid) directly. resolve_cart_item is gone
because Cart is gone — the S8.M9-M12 direct-order flow replaces multi-item
carts with single-form checkout.

Entry points still used by messenger:
    try_parse_order_form(text) -> dict         # extract Name/Phone/Address/Transaction ID lines
    determine_delivery_zone(biz_addr, cust_addr) -> "inside" | "outside"
    get_active_draft_order(db, page_id, psid) -> Order | None
    get_order_by_status(db, page_id, psid, statuses) -> Order | None
"""
from __future__ import annotations

import re
import uuid
from typing import Iterable, Optional
from sqlalchemy.orm import Session
from app import models
from app.modules.customers.repositories import orders_repo


# Case-insensitive prefixes recognized in a customer's form reply. Each maps to
# our internal key. Template lines the bot itself emitted ("Product:",
# "Delivery charge:", "Payment ...:") are intentionally NOT in this map — the
# customer echoing them back should be ignored, not treated as data.
# S8.M10 order: "Payer Phone" must match BEFORE "Phone" or it gets swallowed.
_FIELD_PREFIXES = [
    (re.compile(r"^\s*name\s*:", re.IGNORECASE), "customer_name"),
    (re.compile(r"^\s*payer\s*phone\s*:", re.IGNORECASE), "payer_phone"),
    (re.compile(r"^\s*phone\s*:", re.IGNORECASE), "phone"),
    (re.compile(r"^\s*address\s*:", re.IGNORECASE), "address"),
    (re.compile(r"^\s*transaction\s*id\s*:", re.IGNORECASE), "transaction_id"),
    (re.compile(r"^\s*transaction\s*:", re.IGNORECASE), "transaction_id"),
]
REQUIRED_FORM_FIELDS = ("customer_name", "phone", "address", "payer_phone", "transaction_id")

# Phone fields must be exactly 11 digits. Common separators are stripped
# before validation so "017 1234 5678" and "01712-345678" both work.
PHONE_FIELDS = ("phone", "payer_phone")
_PHONE_STRIP_RE = re.compile(r"[\s\-+()]+")
_PHONE_11_DIGITS_RE = re.compile(r"^\d{11}$")


def _normalize_phone(value: str) -> str:
    """Strip common separators (space, dash, plus, parens) from a phone-shaped
    value so validation ignores formatting the customer added."""
    return _PHONE_STRIP_RE.sub("", value or "")


def try_parse_order_form(text: str) -> dict:
    """Line-based parse of a customer's checkout reply. Returns a partial dict
    with whichever of {customer_name, phone, address, payer_phone,
    transaction_id} were found. Phone fields are auto-normalized (separators
    stripped). Empty dict means the message doesn't look like a form reply."""
    if not text:
        return {}

    result: dict = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        for pattern, key in _FIELD_PREFIXES:
            m = pattern.match(line)
            if not m:
                continue
            value = line[m.end():].strip()
            if value:
                if key in PHONE_FIELDS:
                    value = _normalize_phone(value)
                result.setdefault(key, value)
            break
    return result


def invalid_phone_fields(parsed_form: dict) -> list[str]:
    """Return phone-shaped field names in `parsed_form` whose value is present
    but not exactly 11 digits. Missing fields are NOT flagged here — the
    "missing" check handles those separately."""
    bad: list[str] = []
    for field in PHONE_FIELDS:
        value = parsed_form.get(field)
        if value and not _PHONE_11_DIGITS_RE.match(value):
            bad.append(field)
    return bad


_TOKEN_SPLIT_RE = re.compile(r"[\s,،।/\\.\-]+")


def determine_delivery_zone(business_address: str | None, customer_address: str | None) -> str:
    """Return "inside" if the customer's address shares any distinctive token
    (>=3 chars) with the business address, else "outside"."""
    if not business_address or not customer_address:
        return "outside"

    customer_lower = customer_address.lower()
    for token in _TOKEN_SPLIT_RE.split(business_address):
        token = token.strip().lower()
        if len(token) < 3:
            continue
        if token in customer_lower:
            return "inside"
    return "outside"


def get_active_draft_order(
    db: Session, page_id: uuid.UUID, psid: str
) -> Optional[models.Order]:
    return orders_repo.get_active_draft_order(db, page_id, psid)


def get_order_by_status(
    db: Session, page_id: uuid.UUID, psid: str, statuses: Iterable[str]
) -> Optional[models.Order]:
    return orders_repo.get_order_by_status(db, page_id, psid, statuses)


def find_by_txn(
    db: Session, page_id: uuid.UUID, psid: str, transaction_id: str
) -> Optional[models.Order]:
    """S8.M1 — cross-module callers (messenger) use this to short-circuit
    duplicate form submissions before hitting the unique constraint."""
    return orders_repo.find_by_txn(db, page_id, psid, transaction_id)
