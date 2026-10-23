"""Extract price constraints from natural-language product queries.

Handles English, Bengali, and Banglish patterns — no LLM needed.

Entry point:
    extract_price_constraints(text) -> {"min_price": float|None, "max_price": float|None}

Supported patterns (all case-insensitive, Bengali digits auto-converted):
  Max:   "under 400 taka", "400 এর নিচে", "budget 400", "400 টাকার মধ্যে",
         "400 er niche", "400 er modhe", "max 400"
  Min:   "above 400", "400 এর উপরে", "more than 400", "400 er upore"
  Range: "between 200 and 500", "200 to 500 taka", "200-500",
         "200 theke 500 taka", "৩০০ থেকে ৫০০ টাকা", "300 থেকে 500"
"""
from __future__ import annotations
import re

_BN_TO_EN = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")

_NUM  = r"(\d[\d,]*(?:\.\d+)?)"
_CURR = r"(?:৳|tk\.?|taka|টাকা)?"
_SP   = r"\s*"

# Range separators: "to", "theke", "থেকে", "-", "and"
_SEP = r"(?:to|theke|থেকে|-|and)"

# "between 200 and/to 500 taka"  |  "200 to/theke/থেকে/- 500 [taka]"
# Currency allowed BOTH before and after each number so "400 taka to 600 taka" works.
_RANGE_RE = re.compile(
    rf"(?:"
    rf"between\s+{_CURR}{_NUM}\s*{_CURR}\s+{_SEP}\s+{_CURR}{_NUM}\s*{_CURR}"  # between X [cur] and Y [cur]
    rf"|{_CURR}{_NUM}\s*{_CURR}\s*{_SEP}\s*{_CURR}{_NUM}\s*{_CURR}"            # [cur] X [cur] sep [cur] Y [cur]
    rf")",
    re.IGNORECASE,
)

# "under 400 taka", "budget 400", "400 এর নিচে", "400 টাকার মধ্যে", "er niche/modhe/kom"
_MAX_RE = re.compile(
    r"(?:"
    rf"(?:under|below|within|upto?|up\s+to|budget|max(?:imum)?|less\s+than|at\s+most"
    rf"|নিচে|মধ্যে|বাজেট|er\s+niche|er\s+modhe|er\s+kom){_SP}{_CURR}{_SP}{_NUM}"
    r"|"
    rf"{_NUM}{_SP}{_CURR}{_SP}(?:under|below|or\s+less|নিচে|মধ্যে|er\s+niche|er\s+modhe|er\s+kom)"
    r"|"
    rf"{_NUM}{_SP}টাকার\s*(?:নিচে|মধ্যে|কম)"
    r")",
    re.IGNORECASE,
)

# "around 359", "about 400 taka", "approximately 350", "কাছাকাছি ৪০০", "প্রায় ৪০০"
_APPROX_RE = re.compile(
    rf"(?:around|about|approximately|roughly|nearly|kachakachi|কাছাকাছি|প্রায়){_SP}{_CURR}{_SP}{_NUM}"
    rf"|{_NUM}{_SP}{_CURR}{_SP}(?:kachakachi|কাছাকাছি|er\s+kache)",
    re.IGNORECASE,
)
_APPROX_TOLERANCE = 0.20   # ±20 %

# "above 400", "400 এর উপরে", "more than 400", "er upore/beshi"
_MIN_RE = re.compile(
    r"(?:"
    rf"(?:above|over|more\s+than|at\s+least|min(?:imum)?|উপরে|বেশি|er\s+upore|er\s+beshi){_SP}{_CURR}{_SP}{_NUM}"
    r"|"
    rf"{_NUM}{_SP}{_CURR}{_SP}(?:above|over|more\s+than|উপরে|বেশি|er\s+upore)"
    r"|"
    rf"{_NUM}{_SP}টাকার\s*(?:উপরে|বেশি)"
    r")",
    re.IGNORECASE,
)


def _parse(s: str) -> float:
    return float(s.replace(",", ""))


def _first_group(m: re.Match) -> float | None:
    for g in m.groups():
        if g is not None:
            return _parse(g)
    return None


def extract_price_constraints(text: str) -> dict:
    """Return {"min_price": float|None, "max_price": float|None}."""
    normed = (text or "").translate(_BN_TO_EN)

    # Approximate price ("around 359") — checked before range so it wins
    m = _APPROX_RE.search(normed)
    if m:
        val = _first_group(m)
        if val is not None:
            return {
                "min_price": round(val * (1 - _APPROX_TOLERANCE), 2),
                "max_price": round(val * (1 + _APPROX_TOLERANCE), 2),
            }

    # Range check — must come before min/max so "200 to 500" isn't
    # misread as max=200 by _MAX_RE matching "to" as a suffix keyword.
    m = _RANGE_RE.search(normed)
    if m:
        nums = [_parse(g) for g in m.groups() if g is not None]
        if len(nums) >= 2:
            return {"min_price": min(nums), "max_price": max(nums)}

    max_price: float | None = None
    m = _MAX_RE.search(normed)
    if m:
        max_price = _first_group(m)

    min_price: float | None = None
    m = _MIN_RE.search(normed)
    if m:
        min_price = _first_group(m)

    return {"min_price": min_price, "max_price": max_price}
