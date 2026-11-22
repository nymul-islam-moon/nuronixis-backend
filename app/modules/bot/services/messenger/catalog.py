import re

from app.modules.bot.messages import msg
from app.modules.catalog.services import catalog_taxonomy, product_service
from app.modules.pages.services import page_service
from app.modules.pages.services.business_types import build_description


# Any http(s) URL in the customer's message triggers the post-link lookup path.
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


_MEDIA_ATTACHMENT_TYPES = {"image", "video", "audio", "file"}


def _collect_urls(message: dict) -> list[str]:
    """Pull every URL out of an incoming Messenger event — from the text body
    AND from any link-preview attachments (Facebook wraps a shared URL as an
    attachment with the link at `attachment.url` or `attachment.payload.url`).
    Returns a de-duplicated list preserving first-seen order."""
    seen: set[str] = set()
    out: list[str] = []

    def _add(candidate) -> None:
        if isinstance(candidate, str) and candidate.startswith("http") and candidate not in seen:
            seen.add(candidate)
            out.append(candidate)

    for match in _URL_RE.findall(message.get("text") or ""):
        _add(match)
    for att in message.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        # Media attachments (photo, sticker, video, voice, file) carry a CDN
        # URL to the file itself, not a shared post — never a product link.
        if att.get("type") in _MEDIA_ATTACHMENT_TYPES:
            continue
        _add(att.get("url"))
        payload = att.get("payload") or {}
        if isinstance(payload, dict):
            _add(payload.get("url"))
    return out


def _detect_target_category(db, page_id, query_text: str) -> str | None:
    """Match the query against the page's actual category names from the DB.
    Returns a category only when exactly one category matches — multiple or
    zero matches both return None so we never guess wrong."""
    if not query_text:
        return None
    categories = product_service.list_distinct_categories_for_page(db, page_id)
    if not categories:
        return None

    q_low = query_text.lower()
    q_words = {w for w in re.sub(r"[^\w\s]", " ", q_low).split() if len(w) >= 3}

    matches = set()
    for cat in categories:
        if not cat:
            continue
        cat_low = cat.lower()
        cat_words = {w for w in re.sub(r"[^\w\s]", " ", cat_low).split() if len(w) >= 3}
        # Hit if: a category word appears in the query OR the full category
        # name is a substring of the query (handles multi-word categories).
        if cat_words & q_words or cat_low in q_low:
            matches.add(cat)

    if len(matches) == 1:
        return next(iter(matches))
    return None


def _load_business_settings(db, page_id: str) -> dict:
    """Read business settings from BusinessProfile for checkout form pre-fill."""
    page = page_service.get_page_by_meta_id(db, page_id)
    if not page or not page.business_profile:
        return {}
    bp = page.business_profile
    return {
        "business_address": bp.business_address,
        "delivery_charge_default": bp.delivery_charge_default,
        "delivery_area_overrides": bp.delivery_area_overrides or [],
        "max_delivery_days": bp.max_delivery_days,
        "cod_enabled": bp.cod_enabled,
        "accepted_payment_methods": bp.accepted_payment_methods or [],
    }


def page_link(page) -> str | None:
    """The shop's Facebook Page address: the saved Page URL, else facebook.com/<page id>."""
    if page is None:
        return None
    if page.page_url:
        return page.page_url
    return f"https://facebook.com/{page.meta_page_id}" if page.meta_page_id else None


def _get_catalog_summary(db, page_id) -> str:
    """What the shop sells: the owner's own words ("What do you mainly sell?") or the business types, then the
    kinds of product the shop really has (read from its products), else example product names. Ends with the
    Facebook page link so the customer can browse the full catalog."""
    page = page_service.get_page(db, page_id)
    bp = page.business_profile if page else None
    if bp and bp.main_products:
        summary = msg.get("catalog.main_products", products=bp.main_products)
    elif bp and bp.business_types:
        summary = build_description(bp.business_types, "bn")
    else:
        summary = msg.get("catalog.default_summary")
    examples = catalog_taxonomy.kind_names(db, page_id) or product_service.example_names(db, page_id)
    if examples:
        summary += msg.get("catalog.examples", names=", ".join(examples))

    page_url = page_link(page)
    if page_url:
        summary += msg.get("catalog.browse_page_suffix", url=page_url)
    return summary
