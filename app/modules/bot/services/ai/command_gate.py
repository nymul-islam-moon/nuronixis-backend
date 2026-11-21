"""Command gate: which customer messages are SYSTEM COMMANDS.

A system command has a fixed shape that this app defined itself — it is not a
guess about meaning, so code handles it directly and the AI is never called:

    place_order   the phrase "Place Order"            -> the order form
    order_code    a message that is only an 11-digit code (or phone) -> order status lookup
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
# Only the code (or an 11-digit phone), with at most a "#" and punctuation around it. A code with words
# ("CANCEL ORDER 48483845201") is a request the AI reads: cancel goes to the owner, status to the order.
ORDER_CODE_ONLY_RE = re.compile(r"^[\s#:.\-]*(\d{11})[\s.!?]*$")


def is_order_code_message(text: str | None) -> bool:
    return bool(ORDER_CODE_ONLY_RE.match(text or ""))
_DIGITS_ONLY_RE = re.compile(r"^\s*\d+\s*$")


_BANGLA_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
# `P104`, `P104 10`, `P104 1kg 2`, `P104 1kg 0`: a product code, then an option and/or a quantity. The code is the
# letter P and 3-5 digits (also `p104`, `P-104`, `P 104`); the older `104` and `#104` still work.
# A code copied from a list keeps its brackets: `[P104] 1kg 2` works too.
# An option code is the product code with the option number after it: P1012 is option 2 of P101 (up to 7 digits).
_CODE_RE = re.compile(r"^\[?(?:#|P[\s-]?)?(\d{3,7})\]?(?:\s+(\S.*))?$", re.IGNORECASE)
_P_PREFIX_RE = re.compile(r"^\[?P[\s-]?\d", re.IGNORECASE)
# `Miniket Rice 1kg 2`, `Sugar 3`: a product's name, maybe an option, and a quantity at the end.
_NAME_QTY_RE = re.compile(r"^(\S.*?)\s+(\d{1,3})$")
# A quantity copied in brackets from a cart line: `[P104] Miniket Rice 1kg (3)` is the same as `... 3`.
_PAREN_QTY_RE = re.compile(r"^(.*\S)\s*\((\d{1,3})\)$")
_REMOVE_RE = re.compile(r"^(?:remove|delete|বাদ\s+দাও|বাদ|মুছে\s+দাও)\s+(\S.*)$", re.IGNORECASE)


def _paren_qty(t: str) -> str:
    m = _PAREN_QTY_RE.match(t)
    return f"{m.group(1)} {m.group(2)}" if m else t


def has_p_prefix(text: str | None) -> bool:
    """True for a code typed with the P prefix (`P104 ...`): unlike a bare number it is a code whenever it
    names one, and a lone number after it is a quantity, never an option number."""
    return bool(_P_PREFIX_RE.match((text or "").strip()))


def parse_code_command(text: str | None) -> tuple[int, str | None, int | None] | None:
    """(code, option, quantity) for a one-line message in the product-code shape, else None.

    A lone number after the code is ambiguous (an option number, or a quantity when the product has no
    options), so it is returned as the option and the caller decides. Order forms span several lines and
    phone numbers are longer than 5 digits, so neither can match."""
    t = _paren_qty((text or "").strip().translate(_BANGLA_DIGITS))
    if not t or "\n" in t or len(t) > 80:
        return None
    m = _CODE_RE.match(t)
    if not m:
        return None
    rest = (m.group(2) or "").strip()
    if not rest:
        return int(m.group(1)), None, None
    tokens = rest.split()
    if len(tokens) >= 2 and tokens[-1].isdigit():
        return int(m.group(1)), " ".join(tokens[:-1]), int(tokens[-1])
    return int(m.group(1)), rest, None


def parse_name_command(text: str | None) -> tuple[str, int] | None:
    """(name and option text, quantity) for a one-line `Product name [option] <quantity>` (or `(quantity)`)
    message, else None.
    Only a shape: the caller checks that the text really starts with one of the Page's product names."""
    t = _paren_qty((text or "").strip().translate(_BANGLA_DIGITS))
    if not t or "\n" in t or len(t) > 80:
        return None
    m = _NAME_QTY_RE.match(t)
    if not m or m.group(1).strip().isdigit():
        return None
    return m.group(1).strip(), int(m.group(2))


def parse_remove_by_name(text: str | None) -> str | None:
    """`remove rice` -> "rice"."""
    t = (text or "").strip()
    if "\n" in t or len(t) > 80:
        return None
    m = _REMOVE_RE.match(t)
    return m.group(1).strip() if m else None


def system_command(text: str | None) -> str | None:
    """Name of the system command `text` is, or None when it is free text."""
    t = text or ""
    if PLACE_ORDER_RE.search(t):
        return "place_order"
    if is_order_code_message(t):
        return "order_code"
    if any(WISHLIST_QTY_RE.match(line.strip()) for line in t.strip().splitlines()):
        return "cart_lines"
    if _DIGITS_ONLY_RE.match(t):
        return "digits"
    return None
