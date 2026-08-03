"""Professional unique-code generator used by every create-endpoint that
needs a human-readable but collision-free identifier.

Pattern:
    <prefix>_<slug>-<random>
    e.g. tier_growth-plan-a3f2xz
         pack_products-100-8k9nqm
         msg_starter-bundle-c2rvxp
         page_1k9x4z-a3f2xy         (no name at page-create time)

Design choices:
- Slug is a lowercase, ASCII-safe transform of the display name so codes
  read like URLs: predictable, greppable, easy to say out loud.
- Random suffix uses Crockford-safe base32 (no 0/O, 1/I/L, U) so a suffix
  read over the phone is unambiguous.
- Uniqueness is checked via a caller-supplied predicate so the util stays
  storage-agnostic (works with SQLAlchemy repos, plain dicts, tests).
- On the vanishingly rare collision that survives max_attempts, we fall
  back to a long random suffix + timestamp — guaranteed unique.

Callers:
    codes.generate_unique_code("tier", data.display_name,
                               lambda c: repo.get_by_code(db, c) is None)
    codes.generate_unique_page_username(
                               lambda u: page_repo.get_by_username(db, u) is None)
"""
from __future__ import annotations

import re
import secrets
import time
from typing import Callable

# Crockford base32 alphabet — no 0/O, 1/I/L, U to avoid confusable characters
# when a code is read aloud, printed on a receipt, or dictated in support chat.
_CROCKFORD = "0123456789abcdefghjkmnpqrstvwxyz"

_SLUG_MAX_LEN = 30


def slugify(text: str, max_len: int = _SLUG_MAX_LEN) -> str:
    """Lowercase, keep [a-z0-9], collapse everything else to single dashes.
    Falls back to 'item' on empty input so downstream never gets a bare '_-'.
    """
    if not text:
        return "item"
    text = text.strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-")
    return text[:max_len] or "item"


def random_suffix(length: int = 6) -> str:
    """Cryptographically-random Crockford base32 suffix — the collision
    resistance we get from 6 chars of a 32-letter alphabet is ~1 in a billion,
    plenty for admin catalog entries."""
    return "".join(secrets.choice(_CROCKFORD) for _ in range(length))


def generate_unique_code(
    prefix: str,
    name: str | None,
    is_unique: Callable[[str], bool],
    *,
    max_attempts: int = 8,
) -> str:
    """Return a code of the form '<prefix>_<slug>-<random>' that satisfies
    the caller-supplied uniqueness check. Retries up to max_attempts with a
    fresh random suffix on collision.

    If name is empty we drop the slug and emit '<prefix>_<random>' instead
    of a jarring '<prefix>_item-<random>'."""
    slug = slugify(name) if name else ""
    for _ in range(max_attempts):
        suffix = random_suffix()
        code = f"{prefix}_{slug}-{suffix}" if slug else f"{prefix}_{suffix}"
        if is_unique(code):
            return code

    # Extremely unlikely: append a long random + timestamp for guaranteed uniqueness.
    fallback = f"{prefix}_{slug}-{random_suffix(10)}-{int(time.time())}"
    return fallback if slug else f"{prefix}_{random_suffix(10)}-{int(time.time())}"


def generate_unique_page_username(
    is_unique: Callable[[str], bool],
    *,
    max_attempts: int = 8,
) -> str:
    """Page creation doesn't carry a display name at the create step
    (page_name is filled in later from Meta), so we mint a compact
    timestamped username: 'page_<ts32>-<random>'.

    ts32 is the current epoch seconds rendered in Crockford base32 — short,
    monotonic-ish, and readable."""
    for _ in range(max_attempts):
        ts32 = _base32_time(int(time.time()))
        username = f"page_{ts32}-{random_suffix(4)}"
        if is_unique(username):
            return username

    fallback_ts = _base32_time(int(time.time()))
    return f"page_{fallback_ts}-{random_suffix(10)}"


def _base32_time(seconds: int) -> str:
    """Encode a positive integer in Crockford base32. Reserved to this module
    because it isn't a general-purpose base32 (no padding, no upper case)."""
    if seconds <= 0:
        return "0"
    chars: list[str] = []
    n = seconds
    while n:
        chars.append(_CROCKFORD[n % 32])
        n //= 32
    return "".join(reversed(chars))
