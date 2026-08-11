"""Extract price constraints from natural-language product queries.

Handles English, Bengali, and Banglish patterns — no LLM needed.

Entry point:
    extract_price_constraints(text) -> {"min_price": float|None, "max_price": float|None}
"""
from __future__ import annotations
import re

_BN_TO_EN = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")

_NUM = r"(\d[\d,]*(?:\.\d+)?)"   # one capture group per pattern
_CURR = r"(?:৳|tk\.?|taka|টাকা)?"
_SP = r"\s*"

# "under 400 taka", "400 এর নিচে", "budget 400", "400 টাকার নিচে/মধ্যে"
_MAX_RE = re.compile(
    r"(?:"
    # prefix keyword before amount
    rf"(?:under|below|within|upto?|up\s+to|budget|max(?:imum)?|less\s+than|at\s+most|নিচে|মধ্যে|বাজেট|er\s+niche|er\s+modhe|er\s+kom){_SP}{_CURR}{_SP}{_NUM}"
    r"|"
    # amount then suffix keyword
    rf"{_NUM}{_SP}{_CURR}{_SP}(?:under|below|or\s+less|নিচে|মধ্যে|er\s+niche|er\s+modhe|er\s+kom)"
    r"|"
    # X টাকার নিচে / X টাকার মধ্যে
    rf"{_NUM}{_SP}টাকার\s*(?:নিচে|মধ্যে|কম)"
    r")",
    re.IGNORECASE,
)

# "above 400", "400 এর উপরে", "more than 400"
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

# "between 200 and 500" / "200 to 500 taka"
_RANGE_RE = re.compile(
    rf"(?:between\s+{_CURR}{_NUM}\s+(?:and|to)\s+{_CURR}{_NUM}"
    rf"|{_NUM}\s*(?:to|-)\s*{_NUM}\s*{_CURR}(?:\s+range)?)",
    re.IGNORECASE,
)


def _parse(s: str) -> float:
    return float(s.replace(",", ""))


def _first_group(m: re.Match) -> float | None:
    """Return the first non-None capture group as float."""
    for g in m.groups():
        if g is not None:
            return _parse(g)
    return None


def extract_price_constraints(text: str) -> dict:
    """Return {"min_price": float|None, "max_price": float|None}."""
    normed = (text or "").translate(_BN_TO_EN)

    # Range check first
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
