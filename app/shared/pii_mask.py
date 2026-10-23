"""Masking of customer contact details in conversation text (N52).

Used for what System Monitor access tokens receive. The unmasked text stays in
the log files and in the admin panel; the token API only ever sees the result
of `mask_text`. Pattern based and deliberately conservative: it hides phone
numbers, payment / transaction ids and email addresses, and leaves names,
addresses, prices, quantities, order codes and normal words readable.

    01712345678            ->  ••••••••678
    Transaction ID: 9G7AB  ->  Transaction ID: ••G7AB   (keeps the last 3)
    jamal@gmail.com        ->  j•••@gmail.com
"""
from __future__ import annotations

import re

from app.shared import order_code

_MASK = "•"
_KEEP = 3

# Latin + Bangla digits; Bangla ones are typed by customers too.
_BANGLA = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
_DIGIT = "0-9০-৯"

_EMAIL = re.compile(r"\b([A-Za-z0-9])[A-Za-z0-9._%+-]*@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)\b")

# Checkout-form labels (config/bot_messages.json form.label.*) plus the usual
# ways a customer writes them. An optional "(hint)" after the colon is kept.
_LABELED = re.compile(
    r"(?im)^([ \t]*(?:contact[ _-]*phone|payment[ _-]*phone|payer[ _-]*phone|"
    r"(?:transaction|trx|txn|tnx)[ _-]*id|transaction)[ \t]*[:：][ \t]*(?:\([^)\n]*\)[ \t]*)?)(.*)$"
)

# 7+ digits, optionally split by single spaces or dashes ("01712-345678").
_NUMBER = re.compile(rf"(?<![\w{_DIGIT}])(\+?[{_DIGIT}](?:[ \-]?[{_DIGIT}]){{6,}})(?![{_DIGIT}])")
_BD_PHONE = re.compile(r"^(?:\+?88)?01[3-9]\d{8}$")


def _keep_tail(value: str) -> str:
    v = value.strip()
    if not v:
        return value
    if len(v) <= _KEEP:
        return _MASK * len(v)
    return _MASK * (len(v) - _KEEP) + v[-_KEEP:]


def _mask_digits(run: str) -> str:
    total = sum(ch.isdigit() for ch in run)
    seen = 0
    out = []
    for ch in run:
        if ch.isdigit():
            seen += 1
            out.append(ch if seen > total - _KEEP else _MASK)
        else:
            out.append(ch)
    return "".join(out)


def _number(match: re.Match) -> str:
    run = match.group(1)
    digits = re.sub(r"\D", "", run.translate(_BANGLA))
    if _BD_PHONE.match(digits):
        return _mask_digits(run)
    # An 11-digit, Luhn-valid number is a customer-facing order code (not a
    # phone): customers quote those, and they are useful to read.
    if len(digits) == order_code.CODE_LENGTH and order_code.is_valid_format(digits):
        return run
    return _mask_digits(run)


def mask_text(text) -> str:
    s = "" if text is None else str(text)
    s = _LABELED.sub(lambda m: m.group(1) + _keep_tail(m.group(2)), s)
    s = _EMAIL.sub(lambda m: f"{m.group(1)}{_MASK * 3}@{m.group(2)}", s)
    s = _NUMBER.sub(_number, s)
    return s
