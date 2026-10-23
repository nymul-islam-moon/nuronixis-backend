"""Self-verifying 11-digit customer-facing order codes.

Every Order gets a random 11-digit numeric code — 10 random digits + 1 Luhn
checksum digit. Two properties matter:

  1. **Self-validating** — `is_valid_format()` accepts or rejects a candidate
     string using only length + digit + Luhn checks, no database round-trip.
     So when a customer sends garbage that happens to be 11 digits, we skip
     the DB lookup entirely 9 times out of 10.
  2. **Random-looking** — nothing about the code encodes page/customer/time,
     so it can't be enumerated or guessed sequentially.

Uniqueness is guaranteed by a UNIQUE constraint on `orders.order_code`; the
caller should retry generation on IntegrityError. With 10^10 codes and only
thousands of orders per page, collision probability is negligible."""
from __future__ import annotations

import secrets

CODE_LENGTH = 11
BODY_LENGTH = 10  # everything before the Luhn check digit


def _luhn_checksum(digits: str) -> int:
    """Standard Luhn sum. A code is valid iff the total is a multiple of 10."""
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:  # every second digit from the right doubles
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total


def generate() -> str:
    """Return an 11-digit numeric string with a valid Luhn checksum. Uses
    `secrets` (CSPRNG) so codes can't be predicted from a seed."""
    body = "".join(str(secrets.randbelow(10)) for _ in range(BODY_LENGTH))
    check = (10 - _luhn_checksum(body + "0") % 10) % 10
    return f"{body}{check}"


def is_valid_format(code: str | None) -> bool:
    """True when `code` is a valid 11-digit Luhn-verified string. Uses NO
    database. Used to filter obvious garbage before hitting the orders table."""
    if not code or len(code) != CODE_LENGTH or not code.isdigit():
        return False
    return _luhn_checksum(code) % 10 == 0
