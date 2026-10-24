"""Order-checkout helpers used by the messenger orchestrator.

Entry points:
    try_parse_order_form(text) -> dict           # extract form lines
    determine_delivery_zone(biz_addr, cust_addr) # "inside" | "outside"
"""
from __future__ import annotations

import re
from app.modules.pages.services import address_fields


# Case-insensitive prefixes recognized in a customer's form reply. Each maps
# to our internal key. Order matters — longer/more-specific labels must come
# BEFORE shorter ones (e.g. "Payer Phone" before "Phone", "Post Code" before
# any single-word address label) so the greedier prefix wins.
_FIELD_PREFIXES = [
    # Contact section
    (re.compile(r"^\s*name\s*:", re.IGNORECASE), "customer_name"),
    (re.compile(r"^\s*(?:contact\s*)?phone\s*:", re.IGNORECASE), "phone"),

    # Payment section — payment_phone must beat the generic phone rule above;
    # scanner is order-sensitive so we insert it just below the pure phone
    # match with a leading anchor that requires the "payer" prefix.
    (re.compile(r"^\s*(?:payment|payer)\s*phone\s*:", re.IGNORECASE), "payment_phone"),
    (re.compile(r"^\s*payment\s*method\s*:", re.IGNORECASE), "payment_method"),
    (re.compile(r"^\s*transaction\s*id\s*:", re.IGNORECASE), "transaction_id"),
    (re.compile(r"^\s*transaction\s*:", re.IGNORECASE), "transaction_id"),

    # Address section — English + Bangla labels for each structured field.
    # "Post Code" before "Street" etc. is only stylistic; regex prefix
    # matching per line means no cross-field ambiguity.
    (re.compile(r"^\s*(?:district|জেলা)\s*(?:\([^)]*\))?\s*:", re.IGNORECASE), "district"),
    (re.compile(r"^\s*(?:upazila|উপজেলা)\s*(?:\([^)]*\))?\s*:", re.IGNORECASE), "upazila"),
    (re.compile(r"^\s*(?:area|union|এলাকা)\s*(?:\([^)]*\))?\s*:", re.IGNORECASE), "union_area"),
    (re.compile(r"^\s*(?:post\s*code|zip|পোস্ট\s*কোড)\s*(?:\([^)]*\))?\s*:", re.IGNORECASE), "post_code"),
    (re.compile(r"^\s*(?:street\s*/?\s*house|street|house|রোড\s*/?\s*বাড়ি|road)\s*(?:\([^)]*\))?\s*:", re.IGNORECASE), "street_address"),
    (re.compile(r"^\s*(?:landmark|ল্যান্ডমার্ক)\s*(?:\([^)]*\))?\s*:", re.IGNORECASE), "landmark"),
]

# Payer phone must be checked BEFORE bare "phone" — put it first in the
# scan order. The list above lists "phone" first for reader clarity, but at
# runtime we reorder so the more specific payment_phone pattern wins.
_FIELD_PREFIXES.sort(key=lambda p: 0 if p[1] == "payment_phone" else 1)

# Base fields that are always required, regardless of address config.
_BASE_REQUIRED_FIELDS = ("customer_name", "phone", "payment_phone", "transaction_id")

# Phone fields must be exactly 11 digits. Common separators are stripped
# before validation so "017 1234 5678" and "01712-345678" both work.
PHONE_FIELDS = ("phone", "payment_phone")
_PHONE_STRIP_RE = re.compile(r"[\s\-+()]+")
_PHONE_11_DIGITS_RE = re.compile(r"^\d{11}$")
_POST_CODE_RE = re.compile(r"^\d{4}$")
_PAYMENT_PHONE_HINT = "(যে নম্বর থেকে পেমেন্ট পাঠিয়েছেন)"
MIN_TRANSACTION_ID_LEN = 6
_DISTRICTS = frozenset('''
bagerhat bandarban barguna barishal barisal bhola bogura bogra brahmanbaria chandpur chapainawabganj
chattogram chittagong chuadanga comilla cumilla coxsbazar cox\'sbazar dhaka dinajpur faridpur feni gaibandha
gazipur gopalganj habiganj jamalpur jashore jessore jhalokathi jhenaidah joypurhat khagrachhari khagrachari
khulna kishoreganj kurigram kushtia lakshmipur lalmonirhat madaripur magura manikganj meherpur moulvibazar
munshiganj mymensingh naogaon narail narayanganj narsingdi natore netrokona nilphamari noakhali pabna
panchagarh patuakhali pirojpur rajbari rajshahi rangamati rangpur satkhira shariatpur sherpur sirajganj
sunamganj sylhet tangail thakurgaon
'''.split())


def required_form_fields(address_config: list | None) -> tuple[str, ...]:
    """Combine the base required fields with any address fields the page
    owner marked required. Order matches display order for stable
    'missing fields' messages."""
    required_addr = [
        item["key"] for item in address_fields.enabled_fields(address_config)
        if item["required"]
    ]
    return _BASE_REQUIRED_FIELDS + tuple(required_addr)


def _normalize_phone(value: str) -> str:
    """Strip common separators (space, dash, plus, parens) from a phone-shaped
    value so validation ignores formatting the customer added."""
    return _PHONE_STRIP_RE.sub("", value or "")


def try_parse_order_form(text: str) -> dict:
    """Line-based parse of a customer's checkout reply. Returns a partial dict
    with whichever of {customer_name, phone, address, payment_phone,
    transaction_id} were found. Phone fields are auto-normalized (separators
    stripped). Empty dict means the message doesn't look like a form reply."""
    if not text:
        return {}

    result: dict = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        for pattern, key in _FIELD_PREFIXES:
            m = pattern.match(line)
            if not m:
                continue
            value = line[m.end():].strip().replace(_PAYMENT_PHONE_HINT, "").strip()
            if value:
                if key in PHONE_FIELDS:
                    value = _normalize_phone(value)
                result.setdefault(key, value)
            break
    return result


def has_form_signal(parsed_form: dict) -> bool:
    """True if the parsed dict looks like an order-form reply rather than
    random chat. Any address field or payment-side field is enough — we
    don't require every base field so partials still route to the form
    handler (which then re-prompts)."""
    signal_keys = (
        "transaction_id", "payment_phone", "payment_method",
        "district", "upazila", "union_area",
        "post_code", "street_address", "landmark",
    )
    return any(parsed_form.get(k) for k in signal_keys)


def compose_address(parsed_form: dict) -> str:
    """Join the structured address fields into a single string. Used for
    zone detection + any legacy display path. Only non-empty parts are
    included, in the canonical display order."""
    order = ("street_address", "union_area", "upazila", "district", "post_code", "landmark")
    parts = [str(parsed_form.get(k)).strip() for k in order if parsed_form.get(k)]
    return ", ".join(p for p in parts if p)


def invalid_post_code(parsed_form: dict) -> bool:
    """True if post_code is present but not exactly 4 digits."""
    value = parsed_form.get("post_code")
    return bool(value) and not _POST_CODE_RE.match(value.strip())


def invalid_payment_method(parsed_form: dict, accepted: list | None) -> bool:
    """True if a payment method is given but is not one the page accepts.
    No accepted list configured -> nothing to check against."""
    value = (parsed_form.get("payment_method") or "").strip().lower()
    names = {str(m.get("method", "")).lower() for m in (accepted or []) if isinstance(m, dict)}
    names.discard("")
    return bool(value and names and value not in names)


def short_transaction_id(parsed_form: dict) -> bool:
    value = (parsed_form.get("transaction_id") or "").strip()
    return bool(value) and len(value) < MIN_TRANSACTION_ID_LEN


def invalid_district(parsed_form: dict) -> bool:
    """True for an ASCII district that is not one of the 64 districts.
    Bangla text is not checked (no list of spellings)."""
    value = (parsed_form.get("district") or "").strip()
    if not value or not value.isascii():
        return False
    key = re.sub(r"[^a-z']", "", value.lower())
    return key not in _DISTRICTS


def invalid_phone_fields(parsed_form: dict) -> list[str]:
    """Return phone-shaped field names in `parsed_form` whose value is present
    but not exactly 11 digits. Missing fields are NOT flagged here — the
    "missing" check handles those separately."""
    bad: list[str] = []
    for field in PHONE_FIELDS:
        value = parsed_form.get(field)
        if value and not _PHONE_11_DIGITS_RE.match(value):
            bad.append(field)
    return bad


_TOKEN_SPLIT_RE = re.compile(r"[\s,،।/\\.\-]+")


def determine_delivery_zone(business_address: str | None, customer_address: str | None) -> str:
    """Return "inside" if the customer's address shares any distinctive token
    (>=3 chars) with the business address, else "outside"."""
    if not business_address or not customer_address:
        return "outside"

    customer_lower = customer_address.lower()
    for token in _TOKEN_SPLIT_RE.split(business_address):
        token = token.strip().lower()
        if len(token) < 3:
            continue
        if token in customer_lower:
            return "inside"
    return "outside"


