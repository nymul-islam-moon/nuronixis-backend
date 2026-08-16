"""Order-checkout helpers used by messenger.py. Deliberately code-level (no LLM
call) — form parsing is a strict field-prefix scan and delivery-zone detection
is a case-insensitive substring test against the business's own address.

Entry points used by messenger:
    try_parse_order_form(text) -> dict         # extract Name/Phone/Address/Transaction ID lines
    determine_delivery_zone(biz_addr, cust_addr) -> "inside" | "outside"
    resolve_cart_item(db, cart_id, product_reference) -> CartItem | None  # match product name in cart
    get_active_draft_order(db, profile_id) -> Order | None
    get_order_by_status(db, profile_id, statuses) -> Order | None
"""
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
_FIELD_PREFIXES = [
    (re.compile(r"^\s*name\s*:", re.IGNORECASE), "customer_name"),
    (re.compile(r"^\s*phone\s*:", re.IGNORECASE), "phone"),
    (re.compile(r"^\s*address\s*:", re.IGNORECASE), "address"),
    # Both "Transaction ID:" and the shorter "Transaction:" — the bot sends the
    # former but real users often drop the "ID" when replying with just the txn.
    (re.compile(r"^\s*transaction\s*id\s*:", re.IGNORECASE), "transaction_id"),
    (re.compile(r"^\s*transaction\s*:", re.IGNORECASE), "transaction_id"),
]


def try_parse_order_form(text: str) -> dict:
    """Line-based parse of a customer's checkout reply. Returns a partial dict
    with whichever of {customer_name, phone, address, transaction_id} were
    found. Empty dict means the message doesn't look like a form reply at all
    — the caller falls through to the checkout-lock path in that case."""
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
            # An empty value (customer echoed our blank template line back verbatim)
            # is intentionally NOT recorded — that would falsely make effective_X truthy.
            if value:
                # First occurrence wins — a re-sent form with the same field
                # twice should stick with the top-most value.
                result.setdefault(key, value)
            break
    return result


# Delivery-zone detection: split the business's address into tokens of length
# >= 3 (dropping short prepositions/numerics), then case-insensitively substring-
# test each against the customer's address. Any hit -> "inside", otherwise
# "outside". No LLM call.
_TOKEN_SPLIT_RE = re.compile(r"[\s,،।/\\.\-]+")


def determine_delivery_zone(business_address: str | None, customer_address: str | None) -> str:
    """Return "inside" if the customer's address shares any distinctive token
    (>=3 chars) with the business address, else "outside". Missing inputs
    default to "outside" — safer to charge the higher rate than the lower one
    when we can't tell."""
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


def resolve_cart_item(db, cart_id: uuid.UUID, product_reference: str) -> models.CartItem | None:
    """Match product_reference against the cart's current CartItems using fuzzy
    matching (pg_trgm similarity). Returns the CartItem if exactly one clear match
    is found; returns None if zero matches or multiple ambiguous matches.

    Used by cart_modify intent to identify which item the customer wants to
    remove/modify."""
    if not product_reference or not product_reference.strip():
        return None

    normalized = product_reference.strip().lower()

    # Get all items in this cart
    items = orders_repo.list_cart_items(db, cart_id)
    if not items:
        return None

    # Try exact match first (case-insensitive)
    exact = [item for item in items if item.product_name.lower() == normalized]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return None  # Ambiguous

    # Try fuzzy match using pg_trgm similarity
    similarity_scores = []
    for item in items:
        sim = orders_repo.similarity_score(db, item.product_name, normalized)
        if sim and sim > 0.35:  # Reuse search.py's fuzzy threshold
            similarity_scores.append((item, sim))

    if len(similarity_scores) == 1:
        return similarity_scores[0][0]

    if len(similarity_scores) > 1:
        # Multiple fuzzy matches — too ambiguous
        return None

    return None


def get_active_draft_order(
    db: Session, profile_id: uuid.UUID
) -> Optional[models.Order]:
    """Return the most recent 'draft' Order for a CustomerProfile, or None.
    Thin cross-module wrapper — the bot module reads this instead of importing
    orders_repo directly."""
    return orders_repo.get_active_draft_order(db, profile_id)


def get_order_by_status(
    db: Session, profile_id: uuid.UUID, statuses: Iterable[str]
) -> Optional[models.Order]:
    """Return the first Order matching any of the given statuses for a
    customer profile, or None."""
    return orders_repo.get_order_by_status(db, profile_id, statuses)
