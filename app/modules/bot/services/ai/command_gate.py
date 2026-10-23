"""Command gate: which customer messages are SYSTEM COMMANDS.

A system command has a fixed shape that this app defined itself — it is not a
guess about meaning, so code handles it directly and the AI is never called:

    place_order   the phrase "Place Order"            -> the order form
    order_code    an 11-digit token                    -> order status lookup
    cart_lines    a line `Product name (qty)`          -> cart update
    digits        a message that is only digits        -> "not an order id" reply

The filled-in order form, shared post links, attachments and an exact product
name typed alone are recognised earlier in the pipeline.
"""
from __future__ import annotations

import re

PLACE_ORDER_RE = re.compile(r"\bplace\s+order\b", re.IGNORECASE)
# "ProductName (N)" — N is a non-negative integer. Matched per line so one
# message can update several items at once.
WISHLIST_QTY_RE = re.compile(r"^(.+?)\s*\((\d+)\)\s*$")
ORDER_CODE_RE = re.compile(r"\b(\d{11})\b")
_DIGITS_ONLY_RE = re.compile(r"^\s*\d+\s*$")


def system_command(text: str | None) -> str | None:
    """Name of the system command `text` is, or None when it is free text."""
    t = text or ""
    if PLACE_ORDER_RE.search(t):
        return "place_order"
    if ORDER_CODE_RE.search(t):
        return "order_code"
    if any(WISHLIST_QTY_RE.match(line.strip()) for line in t.strip().splitlines()):
        return "cart_lines"
    if _DIGITS_ONLY_RE.match(t):
        return "digits"
    return None
