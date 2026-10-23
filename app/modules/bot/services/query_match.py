"""Does a "similar products" list actually contain what the customer asked for?

When the bot answers with similar products (search tier "choose"), the opening
line must not say "yes, we have it" if the customer named a specific product —
brand, size, variant — that none of the listed products matches. That covers a
product that never existed and one the owner put on Hold (hidden from search,
so indistinguishable from a missing one).

Pure text matching, no I/O: the caller supplies the page's product words.
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from typing import Callable, Iterable

_BN_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
_UNITS = {
    "l": "l", "lt": "l", "ltr": "l", "liter": "l", "litre": "l",
    "kg": "kg", "g": "g", "gm": "g", "gram": "g", "grams": "g", "ml": "ml",
    "pc": "pc", "pcs": "pc", "piece": "pc", "pieces": "pc",
}
_BN_UNITS = {"লিটার": "l", "লিঃ": "l", "লি": "l", "কেজি": "kg", "গ্রাম": "g", "মিলি": "ml", "পিস": "pc"}
_NUM_UNIT = re.compile(r"(\d+(?:\.\d+)?)\s*([a-z]+)\b")
_NUM_UNIT_BN = re.compile(r"(\d+(?:\.\d+)?)\s*(লিটার|লিঃ|কেজি|গ্রাম|মিলি|পিস|লি)")
_EDGE_PUNCT = "!\"#$%&'()*+,./:;<=>?@[\\]^_`{|}~।“”‘’…–—-"
_FUZZY_MIN_LEN = 5
_FUZZY_RATIO = 0.84


def tokens(text: str | None) -> list[str]:
    """Lower-cased words, with `5 L` / `5ltr` / `5 litre` all becoming `5l`."""
    t = unicodedata.normalize("NFKC", text or "").lower().translate(_BN_DIGITS)
    t = _NUM_UNIT.sub(lambda m: m.group(1) + _UNITS.get(m.group(2), m.group(2)), t)
    t = _NUM_UNIT_BN.sub(lambda m: m.group(1) + _BN_UNITS[m.group(2)], t)
    out = []
    for word in t.split():
        word = word.strip(_EDGE_PUNCT)
        if len(word) >= 2 or word.isdigit():
            out.append(word)
    return out


def _same(a: str, b: str) -> bool:
    if a == b:
        return True
    if any(c.isdigit() for c in a + b):          # sizes and counts must match exactly
        return False
    if len(a) < _FUZZY_MIN_LEN or len(b) < _FUZZY_MIN_LEN:
        return False
    return difflib.SequenceMatcher(None, a, b).ratio() >= _FUZZY_RATIO


def asked_terms(normalized_query: str, raw_text: str,
                page_words: Callable[[list[str]], Iterable[str]]) -> list[str]:
    """The words the customer asked for: the analyzer's cleaned query, plus any
    word of the customer's own text that is a product-name word on this page
    (recovers a brand the analyzer dropped, without counting filler such as
    "do you have"). `page_words(words)` returns those of `words` that appear in
    this page's product names."""
    terms = tokens(normalized_query)
    extra = [t for t in dict.fromkeys(tokens(raw_text)) if t not in terms]
    if extra:
        known = set(page_words(extra))
        terms += [t for t in extra if t in known]
    return list(dict.fromkeys(terms))


def _script(word: str) -> str:
    return "bn" if any("\u0980" <= c <= "\u09ff" for c in word) else "en"


def list_covers(terms: list[str], product_names: Iterable[str]) -> bool:
    """False only when the customer clearly named a specific product that no
    listed product matches. True (nothing to dispute) when:
      - some single listed product contains every asked word (a generic
        "oil 5L" is covered by any 5L oil), or
      - there are no comparable words: Bangla words against all-English names
        (or the reverse) can't be judged by text, the semantic search bridged them, or
      - most asked words are unmatched everywhere ("soyabin tel 5L" against
        "Soybean Oil 5L"): that is a spelling / language difference, not a
        missing brand — a missing brand or size leaves most words matched.
    """
    names = [tokens(n) for n in product_names]
    present = {_script(w) for words in names for w in words}
    comparable = [t for t in terms if _script(t) in present]
    if not comparable or not names:
        return True
    unmet = [sum(1 for t in comparable if not any(_same(t, w) for w in words)) for words in names]
    best = min(unmet)
    if best == 0:
        return True
    return best / len(comparable) > 0.5


def display_name(raw_text: str, normalized_query: str, max_len: int = 60) -> str:
    """What to call the product in the reply: the customer's own words when it is
    a short single line, otherwise the cleaned query."""
    raw = (raw_text or "").strip().strip(_EDGE_PUNCT + " ")
    if raw and "\n" not in raw and len(raw) <= max_len:
        return raw
    return (normalized_query or raw).strip()[:max_len]


def brand_word(raw_text: str | None) -> str | None:
    """The customer's whole message when it is one plain word (letters only, so
    sizes like `1kg` and numbers are out), else None."""
    words = tokens(raw_text)
    if len(words) != 1:
        return None
    word = words[0]
    return word if word.isalpha() and _script(word) == "en" else None


def is_brand_query(word: str, product_names: Iterable[str], min_products: int = 2) -> bool:
    """True when `word` opens at least `min_products` of the given product names
    ("ACI Pure Chili Powder", "ACI Aroma Rice"): a brand the customer is asking
    for, whose products should all be listed rather than narrowed to one."""
    first_words = (next(iter(tokens(name)), None) for name in product_names)
    return sum(1 for w in first_words if w == word) >= min_products
