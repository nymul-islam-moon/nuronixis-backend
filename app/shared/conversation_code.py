"""Conversation codes (N52).

A conversation is one customer of one page. Its code is
`cv-` + 12 base32 characters of HMAC-SHA256(SECRET_KEY, "conv:{page_id}:{psid}"):

  - stable (same page + customer -> same code), nothing is stored;
  - not the customer's Facebook id, and not guessable without SECRET_KEY;
  - dies with the conversation log (kept for today + yesterday only).

The owner copies a code from Admin -> Conversation Logs and gives it to a
System Monitor token holder, who can then open exactly that conversation.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re

from app.core.settings import settings

CODE_RE = re.compile(r"^cv-[A-Z2-7]{12}$")


def conversation_code(page_id, psid: str) -> str:
    digest = hmac.new(settings.SECRET_KEY.encode(), f"conv:{page_id}:{psid}".encode(), hashlib.sha256).digest()
    return "cv-" + base64.b32encode(digest)[:12].decode()


def is_code(value: str) -> bool:
    return bool(CODE_RE.match(value or ""))


def codes_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())
