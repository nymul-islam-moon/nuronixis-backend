"""Redaction helpers for log lines that mention customers (N6).

Bot logs used to print the full Meta event and every customer message and
reply verbatim — including checkout forms with name, phone, address and
payment transaction id. These helpers keep logs useful for debugging
(which customer, how long, what kind of message) without the personal data.
"""
from __future__ import annotations

import re

_DIGITS = re.compile(r"\d{4,}")
# Labels the checkout form uses (form_builder.py); any of them means the text
# is a filled-in form and is never echoed, even partially.
_FORM_MARKERS = ("transaction id", "payment phone", "contact phone", "street/house", "post code")
_PREVIEW_CHARS = 60


def mask_psid(psid) -> str:
    """Keep the last 4 characters — enough to follow one conversation."""
    s = str(psid or "")
    return f"…{s[-4:]}" if len(s) > 4 else "…"


def mask_tail(value, keep: int = 3) -> str:
    """Payment ids / phone numbers: only the last few characters."""
    s = str(value or "")
    return f"…{s[-keep:]}" if s else "<none>"


def summarize_text(text) -> str:
    """Short, digit-masked preview plus length. Checkout forms → '<form>'."""
    if text is None:
        return "<none>"
    s = str(text)
    if any(m in s.lower() for m in _FORM_MARKERS):
        return f"<form len={len(s)}>"
    preview = _DIGITS.sub(lambda m: "#" * len(m.group()), s.replace("\n", " "))
    if len(preview) > _PREVIEW_CHARS:
        preview = preview[:_PREVIEW_CHARS] + "…"
    return f"{preview!r} (len={len(s)})"


def summarize_event(event: dict) -> str:
    """One-line description of a Meta messaging event without its content."""
    event = event or {}
    message = event.get("message") or {}
    kind = "postback" if event.get("postback") else ("echo" if message.get("is_echo") else "message")
    attachments = [a.get("type") for a in (message.get("attachments") or []) if isinstance(a, dict)]
    return (
        f"type={kind} psid={mask_psid((event.get('sender') or {}).get('id'))} "
        f"mid={str(message.get('mid') or '')[-8:]} text={summarize_text(message.get('text'))}"
        + (f" attachments={attachments}" if attachments else "")
    )
