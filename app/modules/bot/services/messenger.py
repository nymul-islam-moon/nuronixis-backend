from decimal import Decimal
from datetime import datetime, timedelta
import json
import os
import re
import traceback
import uuid

import httpx
from sqlalchemy.exc import IntegrityError
from app.integrations.openai_client import get_client

from app.core.database import SessionLocal
from app import models
from app.shared import convo_log
from app.modules.catalog.services.search import cascade as search
from app.modules.bot.services import intent
from app.modules.bot.services import query_rewriter
from app.modules.bot.repositories import conversation_session_repo
from app.core.settings import settings as app_settings
from app.modules.customers.services import orders
from app.modules.pages.services import llm_activation_service, page_service
from app.modules.catalog.services import product_service
from app.modules.catalog.repositories import product_repo
from app.modules.catalog.services.price_extractor import extract_price_constraints
from app.modules.bot.services import conversation_logger
from app.modules.customers.repositories import orders_repo
from app.shared import order_code as order_code_util

# Any http(s) URL in the customer's message triggers the post-link lookup path.
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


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
        _add(att.get("url"))
        payload = att.get("payload") or {}
        if isinstance(payload, dict):
            _add(payload.get("url"))
    return out

def _get_cart(session_row) -> list[dict]:
    """Return the active cart from session_context, or empty list."""
    if not session_row or not session_row.session_context:
        return []
    return list(session_row.session_context.get("cart") or [])


def _save_cart(db, session_row, cart: list[dict]) -> None:
    """Persist cart back to session_context."""
    if not session_row:
        return
    ctx = dict(session_row.session_context or {})
    ctx["cart"] = cart
    session_row.session_context = ctx
    try:
        db.commit()
    except Exception:
        db.rollback()


def _clear_cart(db, session_row) -> None:
    """Remove cart from session_context after order is placed."""
    if not session_row or not session_row.session_context:
        return
    ctx = dict(session_row.session_context)
    ctx.pop("cart", None)
    session_row.session_context = ctx
    try:
        db.commit()
    except Exception:
        db.rollback()


# Customer complaint patterns — detects frustration / negative feedback so the
# bot can acknowledge before doing anything else. Intentionally broad: a few
# false positives that get an apology are far less harmful than ignoring a
# real complaint.
_COMPLAINT_RE = re.compile(
    r"("
    # English
    r"\bwhy\s+(?:didn[''t]t?|don[''t]t?|not|never|no)\b|"
    r"\byou\s+should\b|"
    r"\byou\s+(?:didn[''t]t?|don[''t]t?|never|forgot|missed)\b|"
    r"\bthis\s+is\s+(?:bad|wrong|terrible|awful|annoying)\b|"
    r"\bnot\s+(?:good|right|ok|okay|acceptable|helpful)\b|"
    r"\bwasted\s+(?:my\s+)?time\b|"
    r"\bpoor\s+service\b|"
    # Banglish
    r"\bkeno\s+(?:deni|dilena|janano|boloni|bolena)\b|"
    r"\bjanano\s+uchit\b|"
    r"\bkhub\s+kharap\b|"
    r"\bthik\s+na\b|"
    # Bangla (Bengali script)
    r"কেন\s+(?:দিলে?না?|জানালে?না?|বললে?না?)|"
    r"জানানো\s+উচিত|"
    r"দেওয়া\s+উচিত|"
    r"খুব\s+খারাপ|"
    r"ঠিক\s+না|"
    r"সার্ভিস\s+ভালো\s+না"
    r")",
    re.IGNORECASE,
)

# Customer-facing order code — 11 numeric digits. Every candidate that matches
# this regex is Luhn-validated before we touch the DB (see order_code.py).
_ORDER_CODE_RE = re.compile(r"\b(\d{11})\b")

# Keyword patterns that signal the customer is asking about the status of
# an existing order (not trying to place a new one). Match is case-insensitive
# on the raw incoming text so a rewritten English form still trips it too.
# Kept intentionally narrow — every phrase pairs a status question with an
# order reference, so "I want to order milk" (fresh purchase intent) never
# false-positives.
_ORDER_STATUS_INQUIRY_RE = re.compile(
    r"("
    # English
    r"\border\s+status\b|"
    r"\bmy\s+order\b|"
    r"\btrack(?:ing)?\s+(?:my\s+)?order\b|"
    r"\bcheck\s+(?:my\s+)?order\b|"
    r"\border\s+confirm\w*\b|"
    r"\border\s+update\b|"
    # Banglish
    r"\bamar\s+order\b|"
    r"\border\s+ta\s+ki\b|"
    r"\border\s+konfirm\b|"
    r"\bconfirm\s+hoye\w*\b|"     # covers "confirm hoyeche" and typos like "hoyece"
    r"\bkobe\s+pabo\b|"
    r"\bkobe\s+ashbe\b|"
    r"\bdelivery\s+kobe\b|"
    # Bangla (Bengali script)
    r"অর্ডার\s*(?:টা|টার)?\s*(?:কি|কী)|"
    r"অর্ডার\s+হয়েছে|"
    r"অর্ডার\s+কনফার্ম|"
    r"অর্ডার\s+কোথায়|"
    r"কনফার্ম\s+হয়েছে|"
    r"কবে\s+পাব|"
    r"কবে\s+আসবে"
    r")",
    re.IGNORECASE,
)

# "Add Wishlist" — customer saves last shown product to session cart without
# triggering the payment form. Explicit keyword only; runs before LLM classification.
_WISHLIST_ADD_RE = re.compile(
    r"("
    r"\badd\s+(?:to\s+)?wishlist\b|"
    r"\bwishlist\s*(?:add|e\s*add|te\s*add|te\s*jog)\b|"
    r"\bwishlist\b|"
    r"উইশলিস্টে\s+(?:যোগ|রাখ|add)|"
    r"উইশলিস্ট\s*(?:এ|তে)\s+(?:যোগ|রাখ)"
    r")",
    re.IGNORECASE,
)

# "Place Order" — the ONLY keyword that opens the payment/order form.
_PLACE_ORDER_RE = re.compile(
    r"("
    r"\bplace\s+order\b|"
    r"\border\s+place\b|"
    r"\border\s+d[ei]b[oa]?\b|"
    r"\border\s+korbo?\b|"
    r"\border\s+dite?\s+chai\b|"
    r"অর্ডার\s+দেব|"
    r"অর্ডার\s+করব|"
    r"এখন\s+অর্ডার\s+দ"
    r")",
    re.IGNORECASE,
)

# Bangla + English status labels the customer sees. Keys mirror Order.status.
_ORDER_STATUS_LABELS_BN = {
    "draft": "খসড়া",
    "pending": "প্রক্রিয়াধীন",
    "awaiting_admin_review": "যাচাইয়ের অপেক্ষায়",
    "confirmed": "নিশ্চিত ✅",
    "rejected": "বাতিল ❌",
    "cancelled": "বাতিল",
}


def _format_order_status_reply(order) -> str:
    """Bangla reply summarizing an order's current state. Shared between the
    11-digit-code lookup and the keyword-based status inquiry paths so both
    surface the same shape to the customer."""
    status_bn = _ORDER_STATUS_LABELS_BN.get(order.status, order.status)
    item = order.items[0] if order.items else None
    item_line = f"পণ্য: {item.product_name}\n" if item else ""
    reject_line = (
        f"কারণ: {order.admin_note}\n"
        if order.status == "rejected" and order.admin_note else ""
    )
    return (
        f"🧾 অর্ডার আইডি: {order.order_code}\n"
        f"{item_line}"
        f"স্ট্যাটাস: {status_bn}\n"
        f"{reject_line}"
        f"মোট: ৳{format_currency(order.total_price)}"
    )
from app.modules.pages.services.business_types import build_description

# Canned Bangla reply used when the LLM pre-flight gate blocks a page (LLM disabled,
# no products uploaded yet, etc.). Matches the tone of other in-app apology messages.
GATED_REPLY_BN = "দুঃখিত, এই মুহূর্তে আমরা আপনার বার্তার উত্তর দিতে পারছি না। শীঘ্রই আবার চেষ্টা করুন।"


# Category anchors — each group is one concept expressed across English, Bangla,
# and Banglish. If any variant appears in the query, we look for a customer
# category matching any variant from the SAME group. Stops "baby dress" from
# bleeding into "Women's Floral Print Summer Maxi Dress".
_CATEGORY_ANCHOR_GROUPS = [
    ["baby", "infant", "শিশু", "বেবি"],
    ["kid", "kids", "children", "child", "বাচ্চা"],
    ["women", "woman", "ladies", "female", "মহিলা", "মেয়ে"],
    ["men", "man", "male", "gents", "পুরুষ", "ছেলে"],
    ["grocery", "food", "গ্রোসারি", "খাবার", "খাদ্য"],
    ["beauty", "cosmetic", "skincare", "সৌন্দর্য"],
    ["computer", "pc", "laptop", "কম্পিউটার", "ল্যাপটপ"],
    ["clothing", "clothes", "dress", "shirt", "পোশাক", "কাপড়"],
]


def _detect_target_category(db, page_id, query_text: str) -> str | None:
    """If the query contains an anchor from a concept group AND exactly one of
    the page's categories matches any variant in the SAME group, return that
    category name. Multiple/zero matches → None (don't guess)."""
    if not query_text:
        return None
    q_low = query_text.lower()
    hit_group: list[str] | None = None
    for group in _CATEGORY_ANCHOR_GROUPS:
        if any(v in q_low for v in group):
            hit_group = group
            break
    if hit_group is None:
        return None
    categories = product_service.list_distinct_categories_for_page(db, page_id)
    matches = set()
    for cat in categories:
        cat_low = (cat or "").lower()
        if any(v in cat_low for v in hit_group):
            matches.add(cat)
    if len(matches) == 1:
        return next(iter(matches))
    return None


def _gated_reply_for(db, page: models.Page, reason: str) -> str:
    """Pick the Bangla reply that matches the gate reason. Subscription
    reasons pull from GlobalConfig (halt_message_bangla / grace_message_
    bangla_template); the legacy llm_disabled reason keeps GATED_REPLY_BN."""
    if reason == "subscription_halted":
        from app.core import global_config
        return global_config.halt_message_bangla(db)
    if reason in ("subscription_grace", "subscription_inactive"):
        from app.core import global_config
        from app.modules.billing.services import page_account_service
        acc = page_account_service.get_for_page(db, page.id)
        days_left = 0
        if acc and acc.subscription_state == "grace" and acc.grace_started_at:
            from datetime import datetime
            window = global_config.grace_period_days(db)
            elapsed = (datetime.utcnow() - acc.grace_started_at).days
            days_left = max(0, window - elapsed)
        return global_config.grace_message_bangla(db, days_left)
    return GATED_REPLY_BN


def _llm_gate_check(db, page: models.Page) -> tuple[bool, str]:
    """Return (ok, reason). Runs BEFORE any LLM/embedding call in the webhook.
    Reads a cached snapshot (Redis) of PageAccount so the hot path skips
    Postgres, and does the `active → grace` bookkeeping inline the first
    time expiry is detected — no scheduler dependence."""
    if not llm_activation_service.is_llm_active(db, page.id):
        return False, "llm_disabled"

    from app.integrations import subscription_cache
    snapshot = subscription_cache.get_snapshot(page.id)
    if snapshot is None:
        # Brand-new page — no PageAccount row means no BundlePack has ever
        # been assigned. Treat as inactive so the bot stays silent until an
        # admin attaches a subscription.
        return False, "subscription_inactive"

    state = snapshot.get("subscription_state")
    if state == "halted":
        return False, "subscription_halted"
    if state == "grace":
        return False, "subscription_grace"
    if state == "inactive":
        return False, "subscription_inactive"

    # Real-time expiry check. If server_paid_until has passed, transition
    # the persisted row to `grace` inline so admin views reflect reality
    # without waiting for the weekly cleanup.
    expiry = subscription_cache.parse_expiry(snapshot)
    if expiry is None or expiry < datetime.utcnow():
        from app.modules.billing.services import page_account_service
        acc = page_account_service.get_for_page(db, page.id)
        if acc is not None and acc.subscription_state != "grace":
            acc.subscription_state = "grace"
            acc.grace_started_at = datetime.utcnow()
        if page.llm_enabled:
            page.llm_enabled = False
        db.commit()
        subscription_cache.invalidate(page.id)
        return False, "subscription_grace"

    return True, "ok"

async def _answer_business_info_query(page: models.Page, user_question: str, lang: str | None) -> str:
    """Answer a business_info query by passing full business settings to LLM.

    Fetches all business info fields (address, delivery, payment, hours, policy),
    formats as JSON, and asks LLM to answer the user's question using only that data.
    If a field is empty/null, LLM is instructed to say 'not provided' rather than guess.
    """
    bp = page.business_profile
    if not bp:
        return "আমরা এখনও ব্যবসায়িক তথ্য সেট করিনি। সরাসরি যোগাযোগ করুন।"

    business_info = {
        "business_address": bp.business_address,
        "delivery_charge_default": float(bp.delivery_charge_default) if bp.delivery_charge_default else None,
        "delivery_area_overrides": bp.delivery_area_overrides or [],
        "max_delivery_days": bp.max_delivery_days,
        "return_policy": bp.return_policy,
        "cod_enabled": bp.cod_enabled,
        "accepted_payment_methods": bp.accepted_payment_methods or [],
        "business_types": bp.business_types or [],
        "business_description": build_description(bp.business_types or [], "bn"),
    }

    system_prompt = """আপনি একটি বাংলাদেশী অনলাইন শপের বিনয়ী সহকারী। সর্বদা বাংলায় উত্তর দিন।
নিচের ব্যবসায়িক তথ্য ব্যবহার করুন। অনুমান করবেন না বা বাড়তি তথ্য যোগ করবেন না।

যদি কোনো ক্ষেত্র ফাঁকা বা null থাকে, সৎভাবে বলুন: "এই তথ্যটি এখনও সেট করা হয়নি।"
গ্রাহক যে ভাষায়ই লিখুক না কেন, সর্বদা বাংলায় উত্তর দিন।"""

    user_message = f"""Business Information:
{json.dumps(business_info, indent=2, ensure_ascii=False)}

Customer Question: {user_question}"""

    try:
        client = get_client()

        response = client.chat.completions.create(
            model="gpt-4o",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            temperature=0.3,
        )
        reply = response.choices[0].message.content.strip()
        print(f"[BUSINESS_INFO] LLM answered page_id={page.id} question={user_question[:50]!r}", flush=True)
        return reply
    except Exception as e:
        print(f"[BUSINESS_INFO] LLM call failed: {e}", flush=True)
        return "দুঃখিত, এখন এই তথ্যটি পেতে পারছি না। আবার চেষ্টা করুন।"


# Affirmative / negative shortlists for the cancel-confirmation prompt in the
# checkout-lock path (Part 6). Kept small and code-level — like the follow-up
# word lists in intent.py, these are grammatical function words rather than
# business language, so no LLM/embedding is needed.
CANCEL_AFFIRMATIVE = {"হ্যাঁ", "hae", "hae?", "haa", "ha", "yes", "y", "cancel", "cancel it",
                       "বাতিল", "বাতিল করুন", "বাতিল কর"}
CANCEL_NEGATIVE = {"না", "na", "no", "n", "nah"}
CANCEL_EXPLICIT_KEYWORDS = {"cancel", "বাতিল"}

# Cost-saving decision: incoming customer attachments (image/video/file/audio)
# are no longer downloaded/stored (see app/storage.py's save_image, still used
# nowhere in this flow now) — every attachment type gets this same redirect.
ATTACHMENT_REDIRECT_REPLY_BN = "ছবি বা ফাইলের বদলে লিখে বলুন কী খুঁজছেন — যেমন পণ্যের নাম বা ধরন। এতে আমরা আরও দ্রুত সাহায্য করতে পারব! 😊"
ATTACHMENT_REDIRECT_REPLY_EN = "Instead of a photo or file, please type what you're looking for — like a product name or category. We can help you faster that way! 😊"

async def send_text_message(recipient_psid: str, message_text: str, page_id: str, access_token: str) -> dict:
    """Send a text message to a Messenger user via the Send API, using the
    page credentials resolved from the DB for the page that received the event."""
    url = f"https://graph.facebook.com/v25.0/{page_id}/messages"
    payload = {
        "recipient": {"id": recipient_psid},
        "messaging_type": "RESPONSE",
        "message": {"text": message_text},
    }

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(url, params={"access_token": access_token}, json=payload)
    except Exception as e:
        print(f"[SEND ERROR] to={recipient_psid} exception={e}", flush=True)
        return {"error": str(e)}

    if resp.status_code == 200:
        body = resp.json()
        print(f"[SEND OK] to={recipient_psid} message_id={body.get('message_id')}", flush=True)
        convo_log.record_outbound(message_text, kind="text")
        _log_outbound_if_enabled(page_id, recipient_psid, message_text)
        _decrement_message_count(page_id)
        return body

    print(f"[SEND ERROR] to={recipient_psid} status={resp.status_code} body={resp.text}", flush=True)
    convo_log.record_outbound(message_text, kind="text", extra={"send_error": resp.text, "status": resp.status_code})
    return {"error": resp.text}


def _log_outbound_if_enabled(meta_page_id: str, psid: str, text: str) -> None:
    """Resolve the Page from its Meta id and append the outbound reply to the
    per-page conversation log when the admin toggle is on. Uses a short-lived
    session because send_text_message is called from async contexts that may
    or may not have a live DB session."""
    db = SessionLocal()
    try:
        page = page_service.get_page_by_meta_id(db, meta_page_id)
        conversation_logger.log_outbound(page, psid, text)
    except Exception as exc:
        print(f"[CONV LOG] outbound resolve failed page_id={meta_page_id}: {exc}", flush=True)
    finally:
        db.close()


def _decrement_message_count(meta_page_id: str) -> None:
    """Decrement messages_remaining by 1 for the page after each successful
    outbound send. Handles the active→halted transition and LLM auto-disable
    when the balance hits 0. Uses its own short-lived session for the same
    reason as _log_outbound_if_enabled."""
    from app.modules.billing.repositories import page_account_repo
    db = SessionLocal()
    try:
        page = page_service.get_page_by_meta_id(db, meta_page_id)
        if page is not None:
            page_account_repo.decrement_message(db, page.id)
    except Exception as exc:
        print(f"[MSG DECREMENT] failed page_id={meta_page_id}: {exc}", flush=True)
    finally:
        db.close()


def format_currency(value) -> str:
    """Render a price for a reply: whole amounts with no decimals (৳4992, not
    ৳4992.0), real fractional amounts with 2 decimals (৳49.50). Handles the
    Decimal/float inconsistency between how price and discount_price get
    parsed at upload time (see docs/MESSENGER_SEARCH_INTEGRATION.md) so both
    always render the same way here, regardless of what's in the DB."""
    if value is None:
        return "0"
    value = Decimal(str(value))
    if value == value.to_integral_value():
        return str(int(value))
    return f"{value:.2f}"


def _t(lang: str | None, bn: str, en: str) -> str:
    """Always returns the Bangla version — system responds in Bangla only."""
    return bn


def _price_line(p: dict) -> str:
    """Return a single-line price display for a product in a list.
    Shows discounted price with strikethrough of original when a discount exists."""
    if p.get("discount_price"):
        return f"৳{format_currency(p['discount_price'])} ~~৳{format_currency(p['price'])}~~ 🎉"
    return f"৳{format_currency(p['price'])}"


def _build_product_reply(p: dict, header: str, lang: str | None = None) -> str:
    reply = f"{header}\n{p['product_name']}\nমূল দাম: ৳{format_currency(p['price'])}"
    if p.get("discount_price"):
        reply += (
            f"\n\n🎉 সুখবর! আপনি বিশেষ ছাড় পেয়েছেন — এখন মাত্র ৳{format_currency(p['discount_price'])}!"
            f"\nসীমিত সময়ের অফার, দ্রুত অর্ডার করুন! 🔥"
        )
    reply += f"\n\n{'স্টকে আছে (' + str(p['stock']) + ' পিস)' if p['stock'] > 0 else 'এই মুহূর্তে স্টকে নেই, তবে দ্রুত আসছে!'}"
    if p.get("post_link"):
        reply += f"\n\n🔗 পোস্ট দেখুন: {p['post_link']}"
    return reply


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


def _get_catalog_summary(db, page_id, lang: str | None = None) -> str:
    """Build a catalog summary from the page owner's selected business types.
    Appends a Facebook page link so the customer can browse the full catalog
    when the bot's search didn't hit exactly what they wanted."""
    page = page_service.get_page(db, page_id)
    if page and page.business_profile and page.business_profile.business_types:
        summary = build_description(page.business_profile.business_types, "bn")
    else:
        summary = "আমরা বিভিন্ন পণ্য বিক্রি করি!"

    page_url = None
    if page:
        if page.page_url:
            page_url = page.page_url
        elif page.meta_page_id:
            page_url = f"https://facebook.com/{page.meta_page_id}"
    if page_url:
        summary += f"\n\n🛍️ আপনার পছন্দের পণ্য বা আরও অপশন দেখতে আমাদের পেজে ঘুরে আসুন: {page_url}"
    return summary


def _format_charge(value) -> str:
    """Render a Numeric charge field for display — falls back to a "—" so a
    fresh business with unset settings still gets a readable form."""
    if value is None:
        return "—"
    return format_currency(value)


def _session_last_products(session_row):
    return session_row.last_search_results if session_row and session_row.last_search_results else []


def _format_wishlist_summary(cart: list[dict]) -> str:
    """One line per cart item with price and qty; total appended when >1 item."""
    lines = []
    total = Decimal("0")
    for item in cart:
        price = Decimal(str(item.get("discount_price") or item.get("price") or 0))
        qty = int(item.get("qty") or 1)
        subtotal = price * qty
        total += subtotal
        line = f"• {item['product_name']} — ৳{format_currency(price)}"
        if qty > 1:
            line += f" × {qty} = ৳{format_currency(subtotal)}"
        lines.append(line)
    summary = "\n".join(lines)
    if len(cart) > 1:
        summary += f"\n\nমোট: ৳{format_currency(total)}"
    return summary


def _cart_add_product(db, session_row, product: dict, qty: int = 1) -> list[dict]:
    """Add a product to the session cart; increment qty if it already exists."""
    cart = _get_cart(session_row)
    existing_idx = next(
        (i for i, c in enumerate(cart) if c.get("id") == product.get("id")), None
    )
    if existing_idx is not None:
        cart[existing_idx]["qty"] = cart[existing_idx].get("qty", 1) + qty
    else:
        cart.append({
            "id": product.get("id"),
            "product_name": product.get("product_name"),
            "price": product.get("price"),
            "discount_price": product.get("discount_price"),
            "qty": qty,
            "post_link": product.get("post_link"),
            "category": product.get("category"),
        })
    _save_cart(db, session_row, cart)
    return cart




# S8.C6 — _handle_checkout_flow removed. The whole "collect Name/Phone/Address/
# Transaction ID one message at a time" flow depended on CustomerProfile fields.
# Replaced by the single-shot COD form in S8.M9-M12 (bot sends payment number +
# strict form template, customer replies with all fields at once, Order is
# created inline).


async def process_messaging_event(event: dict, page_id: str):
    """Handle a single Messenger webhook event: media attachments, text
    (incl. test-bot commands and product search), or postbacks. Skips echoes
    of our own outgoing messages.

    Every reply is sent with the page/customer resolved from the DB via
    page_id — no .env fallback. A page_id with no matching Page row means the
    message came in on a page this platform doesn't have a customer for; it's
    logged and dropped rather than guessing which credentials to use."""
    print(f"[WEBHOOK EVENT] {event}", flush=True)

    sender_psid = (event.get("sender") or {}).get("id")
    if not sender_psid:
        return

    message = event.get("message") or {}
    if message.get("is_echo"):
        return

    db = SessionLocal()
    _err_access_token = None
    try:
        page = page_service.get_page_by_meta_id(db, page_id)
        if not page:
            print(f"[WEBHOOK] Unregistered page_id={page_id} — message dropped", flush=True)
            return
        access_token = page.meta_page_access_token
        _err_access_token = access_token

        convo_log.start_event(
            customer_id=None,
            page_id=page_id,
            psid=sender_psid,
            inbound_text=message.get("text"),
            mid=message.get("mid"),
        )

        # LLM pre-flight gate: check if LLM is enabled + subscription active.
        # If not, send a single canned Bangla reply and stop.
        gate_ok, gate_reason = _llm_gate_check(db, page)
        if not gate_ok:
            print(f"[GATE BLOCKED] page={page_id} psid={sender_psid} reason={gate_reason}", flush=True)
            convo_log.set_path(f"gated:{gate_reason}")
            reply_text = _gated_reply_for(db, page, gate_reason)
            await send_text_message(sender_psid, reply_text, page_id, access_token)
            return


        # Log the anchor per-message cost (0.051 BDT). Fine-grained per-call
        # instrumentation is added later; this gives admin the per-page total.
        try:
            from app.shared.cost_logger import log_cost, ANCHOR_PER_MESSAGE_BDT
            log_cost(db, page_id=page.id, operation="webhook_message",
                     cost_bdt=ANCHOR_PER_MESSAGE_BDT,
                     endpoint="/webhook",
                     extra={"psid": sender_psid, "mid": message.get("mid")})
        except Exception as exc:
            print(f"[COST LOG] failed for page={page_id}: {exc}", flush=True)

        # S8.C6 — CustomerProfile removed. Nothing to eager-create; the bot
        # keys everything on (page_id, psid) directly. Orders will snapshot
        # customer name / phone / address when the S8.M10 form parser lands.

        # URL-first short-circuit — Facebook wraps a shared post URL as a
        # link-preview attachment, so we need to try the URL lookup BEFORE
        # the attachment-redirect fires. Text URLs are also covered here so
        # the pure-text path benefits from the same "not found on this page"
        # reply instead of falling through to intent classification.
        _incoming_urls = _collect_urls(message)
        if _incoming_urls:
            for _url in _incoming_urls:
                _linked = product_repo.find_by_post_link_for_page(db, page.id, _url)
                if _linked is not None:
                    convo_log.set_path("intent:product_search:tier=post_link_match")
                    session_info = intent.get_or_update_session(db, sender_psid, page.id, "product_search")
                    lang = session_info.get("preferred_language")
                    p = {
                        "id": str(_linked.id),
                        "product_name": _linked.product_name,
                        "category": _linked.category,
                        "price": float(_linked.price) if _linked.price is not None else None,
                        "discount_price": float(_linked.discount_price) if _linked.discount_price is not None else None,
                        "stock": _linked.stock or 0,
                        "post_link": _linked.post_link,
                    }
                    intent.set_last_search_results(db, sender_psid, page.id, [p])
                    reply = _build_product_reply(p, _t(lang, "আপনার লিংকের পণ্য পেয়েছি ✅", "Found the linked product ✅"), lang)
                    print(f"[REPLY] to={sender_psid} intent=post_link_match reply={reply!r}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return

            # URL(s) present but no product matched → tell the customer their
            # link isn't in this page's catalog. Beats a generic "type it out"
            # redirect when we know exactly what they meant.
            convo_log.set_path("intent:post_link_no_match")
            _page_reload = page_service.get_page(db, page.id)
            _catalog_url = None
            if _page_reload:
                _catalog_url = _page_reload.page_url or (
                    f"https://facebook.com/{_page_reload.meta_page_id}" if _page_reload.meta_page_id else None
                )
            reply = (
                "দুঃখিত, এই লিংকের পণ্যটি আমাদের ক্যাটালগে খুঁজে পাচ্ছি না। 😔\n"
                "পণ্যের নাম লিখে পাঠান, আমরা খুঁজে দেব।"
            )
            if _catalog_url:
                reply += f"\n\n🛍️ আমাদের সব পণ্য এখানে দেখুন: {_catalog_url}"
            print(f"[REPLY] to={sender_psid} intent=post_link_no_match urls={_incoming_urls} reply={reply!r}", flush=True)
            await send_text_message(sender_psid, reply, page_id, access_token)
            return

        # CASE A — incoming media attachment(s): no longer downloaded/stored,
        # every type gets the same polite text-redirect (cost-saving decision).
        # No intent to classify here, so no session write — just a read-only
        # language lookup for a PSID that already switched to English earlier.
        if message.get("attachments"):
            convo_log.set_path("attachment_redirect")
            attachment_lang = intent.get_preferred_language(db, sender_psid, page.id)
            reply = _t(attachment_lang, ATTACHMENT_REDIRECT_REPLY_BN, ATTACHMENT_REDIRECT_REPLY_EN)
            for attachment in message["attachments"]:
                att_type = attachment.get("type")
                print(f"[ATTACHMENT IGNORED] type={att_type} from={sender_psid} — politely redirected, not processed", flush=True)
                print(f"[REPLY] to={sender_psid} query={att_type!r} intent=attachment_redirect reply={reply!r}", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
            return

        # CASE B — text (product search, follow-ups, business info)
        if message.get("text"):
            text = message["text"]
            conversation_logger.log_inbound(page, sender_psid, text)
            session_row = conversation_session_repo.get_for_psid(db, sender_psid, page.id)

            # S8.M10 — payment-form reply parser. Runs BEFORE any intent
            # classification so a filled-in form isn't misclassified as
            # greeting / off_topic. On a complete parse we materialise a
            # self-describing Order (S8.C6 shape) in status
            # `awaiting_admin_review` and ack the customer; on a partial
            # parse we resend the template with the missing fields called out.
            _parsed_form = orders.try_parse_order_form(text)
            _has_form_signal = bool(_parsed_form) and any(
                _parsed_form.get(k) for k in ("transaction_id", "payer_phone", "address")
            )
            if _has_form_signal:
                missing = [k for k in orders.REQUIRED_FORM_FIELDS if not _parsed_form.get(k)]
                if missing:
                    # Human-friendly labels for the retry prompt.
                    _labels = {
                        "customer_name": "Name",
                        "phone": "Phone",
                        "address": "Address",
                        "payer_phone": "Payer Phone",
                        "transaction_id": "Transaction ID",
                    }
                    missing_str = ", ".join(_labels[k] for k in missing)
                    reply = (
                        "ধন্যবাদ! ফরমটিতে কিছু তথ্য মিসিং আছে।\n"
                        f"দয়া করে এই ফিল্ডগুলো পূরণ করে আবার পাঠান: {missing_str}\n\n"
                        "Name: \nPhone: \nAddress: \nPayer Phone: \nTransaction ID: "
                    )
                    print(f"[S8.M10] Form incomplete missing={missing} psid={sender_psid}", flush=True)
                else:
                    _txn = _parsed_form.get("transaction_id")
                    # S8.M1 — idempotency. Same (page, psid, txn) means the
                    # customer resent the form; treat as already-received
                    # instead of racing the DB unique constraint.
                    existing = orders.find_by_txn(db, page.id, sender_psid, _txn)
                    if existing is not None:
                        print(
                            f"[S8.M1] Duplicate form reply id={existing.id} "
                            f"psid={sender_psid} page={page.id} txn={_txn!r} — "
                            f"acking as already-received",
                            flush=True,
                        )
                        reply = (
                            "আপনার এই অর্ডারটি আমরা আগেই পেয়েছি। 🙏\n"
                            "টিম যাচাই করছে — নিশ্চিত হলে আপনাকে জানানো হবে। 😊"
                        )
                    else:
                        biz = _load_business_settings(db, page_id)
                        zone = orders.determine_delivery_zone(
                            biz.get("business_address"), _parsed_form.get("address"),
                        )
                        charge = biz.get("delivery_charge_default")
                        for override in (biz.get("delivery_area_overrides") or []):
                            area = (override.get("area") or "").lower()
                            if area and area in (_parsed_form.get("address") or "").lower():
                                charge = override.get("charge", charge)
                                break

                        # Resolve what was ordered: prefer the accumulated cart
                        # (Fix 3C), fall back to last_search_results[0] for
                        # single-product sessions that predate cart support.
                        _session_row_for_order = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
                        _order_cart = _get_cart(_session_row_for_order)
                        _last_for_order = _session_last_products(_session_row_for_order)
                        _delivery = Decimal(str(charge)) if charge is not None else Decimal("0")

                        if _order_cart:
                            _cart_subtotal = sum(
                                Decimal(str(ci.get("discount_price") or ci.get("price") or 0))
                                * int(ci.get("qty") or 1)
                                for ci in _order_cart
                            )
                            total = _cart_subtotal + _delivery
                        else:
                            _ordered_product = _last_for_order[0] if _last_for_order else None
                            _unit_price = Decimal(str(
                                (_ordered_product or {}).get("discount_price")
                                or (_ordered_product or {}).get("price")
                                or 0
                            )) if _ordered_product else Decimal("0")
                            total = _unit_price + _delivery

                        new_order = models.Order(
                            page_id=page.id,
                            order_code=order_code_util.generate(),
                            psid=sender_psid,
                            customer_name=_parsed_form.get("customer_name"),
                            customer_phone=_parsed_form.get("phone"),
                            customer_address=_parsed_form.get("address"),
                            total_price=total,
                            delivery_zone=zone,
                            delivery_charge=charge,
                            transaction_id=_txn,
                            payer_phone=_parsed_form.get("payer_phone"),
                            status="awaiting_admin_review",
                        )
                        db.add(new_order)
                        db.flush()  # need new_order.id before linking items
                        if _order_cart:
                            for _ci in _order_cart:
                                _ci_price = Decimal(str(_ci.get("discount_price") or _ci.get("price") or 0))
                                db.add(models.OrderItem(
                                    order_id=new_order.id,
                                    product_id=uuid.UUID(_ci["id"]) if _ci.get("id") else None,
                                    product_name=_ci.get("product_name") or "Unknown product",
                                    price=_ci_price,
                                    quantity=int(_ci.get("qty") or 1),
                                ))
                        elif _last_for_order:
                            _ordered_product = _last_for_order[0]
                            _unit_price = Decimal(str(
                                _ordered_product.get("discount_price") or _ordered_product.get("price") or 0
                            ))
                            db.add(models.OrderItem(
                                order_id=new_order.id,
                                product_id=uuid.UUID(_ordered_product["id"]) if _ordered_product.get("id") else None,
                                product_name=_ordered_product.get("product_name") or "Unknown product",
                                price=_unit_price,
                                quantity=1,
                            ))
                        try:
                            db.commit()
                        except IntegrityError:
                            # S8.M1 — safety belt for the concurrent-message
                            # race where two identical form replies arrive
                            # before either commits. The pre-check missed it;
                            # the DB caught it. Ack as duplicate.
                            db.rollback()
                            print(
                                f"[S8.M1] Race hit uq_orders_page_psid_txn "
                                f"psid={sender_psid} page={page.id} txn={_txn!r}",
                                flush=True,
                            )
                            reply = (
                                "আপনার এই অর্ডারটি আমরা আগেই পেয়েছি। 🙏\n"
                                "টিম যাচাই করছে — নিশ্চিত হলে আপনাকে জানানো হবে। 😊"
                            )
                        else:
                            db.refresh(new_order)
                            intent.clear_session_budget(db, sender_psid, page.id)
                            _clear_cart(db, _session_row_for_order)
                            print(
                                f"[S8.M10] Order created id={new_order.id} psid={sender_psid} "
                                f"page={page.id} txn={_txn!r} "
                                f"payer_phone={_parsed_form.get('payer_phone')!r} charge={charge}",
                                flush=True,
                            )
                            reply = (
                                f"ধন্যবাদ! 🙏 আপনার অর্ডার পেয়েছি।\n"
                                f"📦 অর্ডার আইডি: {new_order.order_code}\n\n"
                                "আমাদের টিম পেমেন্ট যাচাই করে অর্ডার নিশ্চিত করবে — সাধারণত ২–৪ ঘন্টার মধ্যে।\n"
                                "নিশ্চিত হলে ডেলিভারি সময় ও ঠিকানা জানানো হবে। 😊"
                            )
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            # B1 — LLM query rewriter. Runs BEFORE follow-up matcher + intent
            # classifier so pronoun-heavy queries like "এটার ছোট সাইজ" resolve
            # to a standalone English search query. Guarded by
            # QUERY_REWRITER_ENABLED — off = passthrough. Skip conditions live
            # inside query_rewriter._should_rewrite (no LLM cost when nothing
            # to resolve).
            text_for_search = text
            rewriter_fired = False
            if app_settings.QUERY_REWRITER_ENABLED:
                text_for_search, rewriter_fired = await query_rewriter.rewrite_query(
                    db, page.id, session_row, text,
                )
                if rewriter_fired:
                    print(
                        f"[QUERY_REWRITER] psid={sender_psid} raw={text!r} rewritten={text_for_search!r}",
                        flush=True,
                    )

            # B1 — append the current inbound turn to session.recent_turns so
            # the NEXT message's rewriter has more context. Cap at last 5. Only
            # appends when a session row exists (created lazily by intent
            # classification on first message from a PSID); first-message
            # rewrites simply skip on empty history.
            if session_row is not None:
                _turns = list(session_row.recent_turns or [])[-4:]
                _turns.append({"role": "user", "text": (text or "")[:400]})
                session_row.recent_turns = _turns
                try:
                    db.commit()
                except Exception:  # noqa: BLE001
                    db.rollback()

            # Checked FIRST, before any intent classification — session-specific context
            # (what was just shown to THIS customer), not a general language pattern.
            followup_result = await intent.try_resolve_followup(db, sender_psid, page.id, text_for_search)
            if followup_result:
                convo_log.set_path("followup")
                session_info = intent.get_or_update_session(db, sender_psid, page.id, "product_search")
                lang = session_info.get("preferred_language")
                p = followup_result["results"][0]
                header = _t(lang, "হ্যাঁ! আমরা এটি পেয়েছি ✅", "Yes! We have this ✅")
                reply = _build_product_reply(p, header, lang)
                # Deliberately do NOT overwrite last_search_results here — it must keep
                # holding the ORIGINAL multi-item list so a later "expensive" after "cheap"
                # still resolves against all the original options, not just the one just shown.
                print(f"[REPLY] to={sender_psid} query={text!r} intent=followup reply={reply!r}", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            # Fix 6 — Re-display previous search results if customer asks for them.
            _PREV_LIST_PATTERNS = re.compile(
                r"আগের\s*(?:লিস্ট|তালিকা|পণ্য)|"
                r"previous\s+(?:list|results?|products?)|"
                r"show\s+(?:again|those|the\s+list)|"
                r"আবার\s+দেখান|"
                r"আগের\s+গুলো",
                re.IGNORECASE,
            )
            if _PREV_LIST_PATTERNS.search(text or ""):
                _prev_row = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
                _prev_results = _session_last_products(_prev_row)
                if _prev_results:
                    session_info = intent.get_or_update_session(db, sender_psid, page.id, "product_search")
                    lang = session_info.get("preferred_language")
                    if len(_prev_results) == 1:
                        p = _prev_results[0]
                        reply = _build_product_reply(p, "আগে দেখানো পণ্য 🔁", lang)
                    else:
                        names = "\n".join(
                            f"- {p['product_name']} ({_price_line(p)})" + (f"\n  🔗 {p['post_link']}" if p.get("post_link") else "")
                            for p in _prev_results
                        )
                        reply = f"আগে দেখানো পণ্যগুলো 🔁\n{names}\n\nকোনটা নেবেন?"
                    print(f"[REPLY] to={sender_psid} query={text!r} intent=prev_results_redisplay reply={reply!r}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return

            # "Add Wishlist" — add the last shown product to the session cart.
            # No payment form; the customer can keep browsing and accumulate items.
            if _WISHLIST_ADD_RE.search(text or ""):
                convo_log.set_path("intent:wishlist_add")
                _ws_row = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
                _ws_last = _session_last_products(_ws_row)
                if not _ws_last:
                    reply = "প্রথমে পণ্য খুঁজুন, তারপর 'Add Wishlist' লিখলে সেটি উইশলিস্টে যাবে। 😊"
                else:
                    _to_add = _ws_last[0]
                    _updated_cart = _cart_add_product(db, _ws_row, _to_add)
                    _p_price = format_currency(_to_add.get("discount_price") or _to_add.get("price") or 0)
                    reply = (
                        f"✅ {_to_add['product_name']} (৳{_p_price}) উইশলিস্টে যোগ হয়েছে!\n\n"
                        f"🛒 উইশলিস্ট ({len(_updated_cart)} টি পণ্য):\n"
                        + _format_wishlist_summary(_updated_cart)
                        + "\n\nআরও পণ্য খুঁজুন, বা 'Place Order' লিখে অর্ডার দিন।"
                    )
                print(f"[REPLY] to={sender_psid} query={text!r} intent=wishlist_add reply={reply!r}", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            # "Place Order" — the only explicit trigger for the payment/order form.
            if _PLACE_ORDER_RE.search(text or ""):
                convo_log.set_path("intent:place_order")
                _po_row = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
                _po_cart = _get_cart(_po_row)
                _po_last = _session_last_products(_po_row)
                if not _po_cart and not _po_last:
                    reply = (
                        "উইশলিস্টে কোনো পণ্য নেই। 😊\n"
                        "প্রথমে পণ্য খুঁজুন, তারপর 'Add Wishlist' দিয়ে যোগ করুন।"
                    )
                    print(f"[REPLY] to={sender_psid} query={text!r} intent=place_order:empty reply={reply!r}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return
                # Build and send the payment form (same logic as checkout_intent below)
                biz = _load_business_settings(db, page_id)
                cod_on = bool(biz.get("cod_enabled"))
                methods = biz.get("accepted_payment_methods") or []
                delivery_charge_raw = biz.get("delivery_charge_default")
                delivery_charge = Decimal(str(delivery_charge_raw)) if delivery_charge_raw is not None else Decimal("0")
                _has_area_overrides = bool(biz.get("delivery_area_overrides"))
                _pending = orders_repo.find_recent_by_psid(db, page.id, sender_psid)
                _pending_reminder = ""
                if _pending is not None and _pending.status == "awaiting_admin_review":
                    _pending_reminder = (
                        "⚠️ আপনার আগের একটি অর্ডার যাচাইয়ের অপেক্ষায়:\n"
                        + _format_order_status_reply(_pending)
                        + "\n\n---\n\n"
                    )
                if not methods:
                    reply = _pending_reminder + (
                        "ধন্যবাদ আগ্রহের জন্য! 🙏\n"
                        "এই মুহূর্তে অর্ডার নেওয়ার ব্যবস্থা প্রস্তুত নেই। "
                        "দয়া করে পেজে সরাসরি মেসেজ করুন।"
                    )
                else:
                    method_lines = "\n".join(
                        f"• {(m.get('method') or '').capitalize() or 'Method'}: {m.get('number') or 'নম্বর নেই'}"
                        for m in methods if isinstance(m, dict)
                    )
                    summary_lines: list[str] = []
                    product_total = Decimal("0")
                    if _po_cart:
                        summary_lines.append("🛒 আপনার উইশলিস্ট")
                        for _ci in _po_cart:
                            _ci_price = Decimal(str(_ci.get("discount_price") or _ci.get("price") or 0))
                            _ci_qty = int(_ci.get("qty") or 1)
                            _ci_subtotal = _ci_price * _ci_qty
                            product_total += _ci_subtotal
                            _ci_line = f"পণ্য: {_ci.get('product_name')} — ৳{format_currency(_ci_price)}"
                            if _ci_qty > 1:
                                _ci_line += f" × {_ci_qty} = ৳{format_currency(_ci_subtotal)}"
                            summary_lines.append(_ci_line)
                        summary_lines.append("")
                    else:
                        _p0 = _po_last[0]
                        unit_price = Decimal(str(_p0.get("discount_price") or _p0.get("price") or 0))
                        product_total = unit_price
                        summary_lines.append("🛒 আপনার অর্ডার")
                        summary_lines.append(f"পণ্য: {_p0.get('product_name')} — ৳{format_currency(unit_price)}")
                        summary_lines.append("")
                    _delivery_label = (
                        f"৳{format_currency(delivery_charge)} (এলাকাভেদে পরিবর্তন হতে পারে)"
                        if _has_area_overrides else f"৳{format_currency(delivery_charge)}"
                    )
                    _delivery_zones_text = ""
                    if _has_area_overrides:
                        _overrides = biz.get("delivery_area_overrides") or []
                        _zone_lines = "\n".join(
                            f"  • {ov.get('area', '?')}: ৳{format_currency(ov.get('charge', 0))}"
                            for ov in _overrides if isinstance(ov, dict)
                        )
                        if _zone_lines:
                            _delivery_zones_text = f"\n📍 ডেলিভারি চার্জ (এলাকাভেদে):\n{_zone_lines}\n"
                    if cod_on:
                        payable_line = (
                            f"💵 আগাম পরিশোধযোগ্য (ডেলিভারি চার্জ): {_delivery_label}\n"
                            f"বাকিটা ({format_currency(product_total)} টাকা) পণ্য হাতে পেয়ে পরিশোধ করবেন।"
                        )
                    else:
                        advance_amount = product_total + delivery_charge
                        payable_line = (
                            f"💵 আগাম পরিশোধযোগ্য মোট: ৳{format_currency(advance_amount)}\n"
                            f"(পণ্য ৳{format_currency(product_total)} + ডেলিভারি {_delivery_label})\n"
                            f"এই পেজে ক্যাশ-অন-ডেলিভারি চালু নেই — সম্পূর্ণ টাকা আগাম পাঠাতে হবে।"
                        )
                    reply = (
                        _pending_reminder
                        + (("\n".join(summary_lines) + "\n") if summary_lines else "")
                        + f"{payable_line}{_delivery_zones_text}\n\n"
                        + "নিচের যেকোনো একটি নম্বরে পাঠান:\n"
                        + f"{method_lines}\n\n"
                        + "পেমেন্ট সম্পন্ন হলে নিচের ফরমটি হুবহু কপি করে পূরণ করে পাঠান:\n\n"
                        + "Name: \nPhone: \nAddress: \nPayer Phone: \nTransaction ID: "
                    )
                print(f"[REPLY] to={sender_psid} query={text!r} intent=place_order reply={reply!r}", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            # Budget follow-up: customer replies with ONLY a price/budget after seeing products.
            # E.g. "my budget is 400 taka" or "400 taka" after seeing a product list.
            # Skip if the message has product keywords (e.g. "tea between 400 to 500") —
            # those are fresh product searches and must go through normal intent classification.
            _price_followup = extract_price_constraints(text)
            _has_price = _price_followup["min_price"] is not None or _price_followup["max_price"] is not None
            _PRICE_NOISE = frozenset({
                "my", "our", "is", "are", "the", "i", "can", "a", "an", "do", "have",
                "budget", "price", "range", "taka", "tk", "টাকা", "বাজেট",
                "under", "below", "above", "over", "between", "around", "about",
                "within", "theke", "to", "and", "er", "থেকে", "নিচে", "মধ্যে", "উপরে",
                # Bangla/Banglish fillers+purchase verbs common in budget phrases
                # e.g. "ami 200 taka r modde nibo" = pure budget filter, not order
                "ami", "r", "modde", "modhye", "diye",
                "nibo", "নিব", "নিবো", "নেব", "নেবো",
                "kinbo", "কিনব", "কিনবো",
                "chai", "চাই", "lagbe", "লাগবে",
            })
            _product_words = [
                w for w in re.sub(r"[^\w\s]", " ", text.lower()).split()
                if w not in _PRICE_NOISE
                and not re.fullmatch(r"[\d,]+(?:\.\d+)?", w)
                and len(w) > 2
            ]
            _is_pure_price_message = _has_price and not _product_words
            if _is_pure_price_message:
                _session_row_check = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
                _last_shown = _session_row_check.last_search_results if _session_row_check else None
                if _last_shown:
                    # Re-search using a query derived from the last shown product names
                    _last_names = " ".join(p["product_name"] for p in _last_shown[:3])
                    _min_p = _price_followup["min_price"]
                    _max_p = _price_followup["max_price"]
                    print(f"[BUDGET FOLLOWUP] re-searching derived_query={_last_names!r} min={_min_p} max={_max_p}", flush=True)
                    _budget_result = await search.search_products(
                        db, page.id, _last_names, limit=5,
                        min_price=_min_p, max_price=_max_p,
                    )
                    session_info = intent.get_or_update_session(db, sender_psid, page.id, "product_search")
                    lang = session_info.get("preferred_language")

                    def _bl():
                        if _max_p and _min_p:
                            return f"৳{format_currency(_min_p)}–৳{format_currency(_max_p)}"
                        if _max_p:
                            return f"৳{format_currency(_max_p)}-এর মধ্যে"
                        return f"৳{format_currency(_min_p)}-এর উপরে"

                    _WL_HINT = (
                        "\n\n💡 উইশলিস্টে যোগ করতে কপি করুন:\n"
                        "Add Wishlist\n\n"
                        "অর্ডার দিতে কপি করুন:\n"
                        "Place Order"
                    )
                    bl = _bl()
                    if _budget_result["tier"] in ("found", "choose", "similar"):
                        if _budget_result["tier"] == "choose":
                            names = "\n".join(
                                f"- {p['product_name']} ({_price_line(p)})" + (f"\n  🔗 {p['post_link']}" if p.get("post_link") else "")
                                for p in _budget_result["results"]
                            )
                            reply = f"হ্যাঁ, {bl} আমাদের কাছে আছে! 😊\n{names}\n\nকোনটা চান?" + _WL_HINT
                            intent.set_last_search_results(db, sender_psid, page.id, _budget_result["results"])
                        else:
                            p = _budget_result["results"][0]
                            reply = _build_product_reply(p, f"{bl} পাওয়া গেছে ✅", lang) + _WL_HINT
                            intent.set_last_search_results(db, sender_psid, page.id, _budget_result["results"])
                    else:
                        reply = f"দুঃখিত, {bl} এই মুহূর্তে কোনো পণ্য পাওয়া যাচ্ছে না। বাজেট একটু বাড়ালে আরও অপশন দেখাতে পারব! 😊"

                    print(f"[REPLY] to={sender_psid} query={text!r} intent=budget_followup reply={reply!r}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return

            # Order code short-circuit. Every 11-digit token in the message is
            # Luhn-verified BEFORE we hit the DB — random 11-digit spam won't
            # even reach the query. On format match we look up scoped to
            # (page, psid) so a customer can only ever see their own orders.
            for _candidate in _ORDER_CODE_RE.findall(text or ""):
                if not order_code_util.is_valid_format(_candidate):
                    continue
                _order = orders_repo.find_by_code_for_psid(db, page.id, sender_psid, _candidate)
                if _order is not None:
                    convo_log.set_path("intent:order_status_lookup")
                    reply = _format_order_status_reply(_order) + "\n\nআর কিছু সাহায্য করতে পারি? 😊"
                    print(f"[REPLY] to={sender_psid} query={text!r} intent=order_status_lookup order={_order.order_code} reply={reply!r}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return

            # Keyword-based order-status inquiry — customer asks about their
            # order without giving an 11-digit code ("amar order ta ki
            # confirm hoyeche?", "what is my order status?"). Runs on the
            # raw text (not text_for_search) because the rewriter could
            # strip the status-question tone; the regex covers all three
            # languages we support.
            if _ORDER_STATUS_INQUIRY_RE.search(text or ""):
                _recent = orders_repo.find_recent_by_psid(db, page.id, sender_psid)
                if _recent is not None:
                    convo_log.set_path("intent:order_status_inquiry")
                    reply = _format_order_status_reply(_recent) + "\n\nআর কিছু সাহায্য করতে পারি? 😊"
                else:
                    convo_log.set_path("intent:order_status_inquiry:none")
                    reply = (
                        "আপনার কোনো সাম্প্রতিক অর্ডার আমাদের কাছে খুঁজে পাচ্ছি না। 🙏\n"
                        "অর্ডার নম্বরটি (১১-সংখ্যার) পাঠালে আমরা তথ্য দিতে পারি।"
                    )
                print(f"[REPLY] to={sender_psid} query={text!r} intent=order_status_inquiry reply={reply!r}", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            # Gap 7: complaint detection — acknowledge before doing anything else.
            # Runs on raw text so sentiment words aren't stripped by the rewriter.
            if _COMPLAINT_RE.search(text or ""):
                convo_log.set_path("intent:complaint")
                reply = (
                    "দুঃখিত! 🙏 আপনার অসুবিধার জন্য আমরা সত্যিই দুঃখিত।\n"
                    "আমরা আরও ভালো সেবা দেওয়ার চেষ্টা করব। আপনার কোনো প্রশ্ন বা সমস্যা থাকলে বলুন — সাহায্য করতে পারলে খুশি হব। 😊"
                )
                print(f"[REPLY] to={sender_psid} query={text!r} intent=complaint reply={reply!r}", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            _recent_turns = list(session_row.recent_turns or []) if session_row else []
            intent_result = await intent.classify_intent(db, text_for_search, recent_turns=_recent_turns)
            convo_log.set_path(f"intent:{intent_result['intent']}")

            # S9.M3 — OpenAI circuit breaker fired. Serve the deterministic
            # Bangla "we're catching up" reply and short-circuit before any
            # downstream branch tries to make another LLM call. No session
            # update — the customer's message hasn't really been processed.
            if intent_result["intent"] == "system_backoff":
                reply = (
                    "একটু ব্যস্ত আছি, দুঃখিত! 🙏\n"
                    "কিছুক্ষণ পরে আবার মেসেজ করুন — আমরা সাহায্য করব। 😊"
                )
                print(f"[REPLY] to={sender_psid} query={text!r} intent=system_backoff (circuit_open)", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            session_info = intent.get_or_update_session(
                db, sender_psid, page.id, intent_result["intent"]
            )
            # Locked in permanently by get_or_update_session on the first "switch_to_english"
            # message; None means default Bangla. Every branch below picks its template off this.
            lang = session_info.get("preferred_language")

            if intent_result["intent"] == "greeting":
                if session_info["is_new_session"]:
                    catalog_summary = _get_catalog_summary(db, page.id)
                    opener = intent_result.get("cached_reply") or "স্বাগতম!"
                    reply = (
                        f"{opener} {catalog_summary}\n\n"
                        "যা করতে পারেন:\n"
                        "• পণ্যের নাম বা ধরন লিখে পাঠান\n"
                        "• পোস্টের লিংক পাঠান — নির্দিষ্ট পণ্য খুঁজে দেব\n"
                        "• আগের অর্ডার ট্র্যাক করতে চান? আপনার ১১-সংখ্যার অর্ডার আইডি পাঠান\n\n"
                        "কী করতে চান বলুন? 😊"
                    )
                else:
                    reply = "হ্যাঁ বলুন, আর কিছু খুঁজছেন? 😊"

            elif intent_result["intent"] == "switch_to_english":
                reply = intent_result.get("cached_reply") or "আমরা বাংলায় কথা বলি! 😊 কী খুঁজছেন বলুন?"

            elif intent_result["intent"] == "identity_probe":
                reply = intent_result.get("cached_reply") or "আমরা সবসময় আপনার সেবায় আছি! 😊 আজ কী খুঁজছেন বলুন, সাহায্য করি!"

            elif intent_result["intent"] == "business_info":
                reply = await _answer_business_info_query(page, text, lang)

            elif intent_result["intent"] == "catalog_overview":
                catalog_summary = _get_catalog_summary(db, page.id)
                reply = f"{catalog_summary}\n\nকোনটা সম্পর্কে আরও জানতে চান?"

            elif intent_result["intent"] == "off_topic":
                reply = intent_result.get("cached_reply") or "আমরা মূলত পণ্য বিক্রি নিয়ে সাহায্য করি! কিছু খুঁজছেন কি?"

            elif intent_result["intent"] == "unrecognized":
                catalog_summary = _get_catalog_summary(db, page.id)
                reply = f"আমি ঠিক বুঝতে পারলাম না। 😊\n\n{catalog_summary}\n\nকী খুঁজছেন বলুন!"

            elif intent_result["intent"] == "cart_modify":
                _product_ref = (intent_result.get("product_reference") or "").strip()
                if _product_ref:
                    _cm_result = await search.search_products(db, page.id, _product_ref, limit=1)
                    if _cm_result and _cm_result.get("results"):
                        _new_p = _cm_result["results"][0]
                        intent.set_last_search_results(db, sender_psid, page.id, [_new_p])
                        reply = (
                            f"ঠিক আছে! উইশলিস্ট আপডেট করা হয়েছে। ✅\n"
                            f"পণ্য: {_new_p['product_name']} ({_price_line(_new_p)})\n\n"
                            "💡 উইশলিস্টে যোগ করতে কপি করুন:\nAdd Wishlist\n\n"
                            "অর্ডার দিতে কপি করুন:\nPlace Order"
                        )
                    else:
                        reply = f"দুঃখিত, '{_product_ref}' পাওয়া যাচ্ছে না। অন্য পণ্যের নাম দিন।"
                else:
                    reply = "কোন পণ্য পরিবর্তন করতে চান? পণ্যের নাম লিখুন।"

            elif intent_result["intent"] == "order_intent":
                # "nibo"/"kinbo" and similar purchase signals → add to wishlist cart.
                # The payment form is ONLY shown when the customer explicitly says
                # "Place Order" (caught by _PLACE_ORDER_RE above) or "checkout_intent".
                _oi_row = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
                _oi_last = _session_last_products(_oi_row)
                if not _oi_last:
                    reply = "কোনো পণ্য দেখানো হয়নি। প্রথমে পণ্য খুঁজুন, তারপর উইশলিস্টে যোগ করুন।"
                else:
                    _oi_product = _oi_last[0]
                    try:
                        _oi_qty = max(1, int(intent_result.get("quantity") or 1))
                    except (TypeError, ValueError):
                        _oi_qty = 1
                    _oi_cart = _cart_add_product(db, _oi_row, _oi_product, _oi_qty)
                    _oi_price = format_currency(_oi_product.get("discount_price") or _oi_product.get("price") or 0)
                    reply = (
                        f"✅ {_oi_product['product_name']} (৳{_oi_price}) উইশলিস্টে যোগ হয়েছে!\n\n"
                        f"🛒 উইশলিস্ট ({len(_oi_cart)} টি পণ্য):\n"
                        + _format_wishlist_summary(_oi_cart)
                        + "\n\nআরও পণ্য খুঁজুন, বা 'Place Order' লিখে অর্ডার দিন।"
                    )
                print(f"[REPLY] to={sender_psid} query={text!r} intent=order_intent(wishlist_add) reply={reply!r}", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            elif intent_result["intent"] == "checkout_intent":
                # checkout_intent (e.g. "checkout korbo") → same as "Place Order".
                _pending = orders_repo.find_recent_by_psid(db, page.id, sender_psid)
                _pending_reminder = ""
                if _pending is not None and _pending.status == "awaiting_admin_review":
                    _pending_reminder = (
                        "⚠️ আপনার আগের একটি অর্ডার যাচাইয়ের অপেক্ষায়:\n"
                        + _format_order_status_reply(_pending)
                        + "\n\n---\n\n"
                    )
                biz = _load_business_settings(db, page_id)
                cod_on = bool(biz.get("cod_enabled"))
                methods = biz.get("accepted_payment_methods") or []
                delivery_charge_raw = biz.get("delivery_charge_default")
                delivery_charge = Decimal(str(delivery_charge_raw)) if delivery_charge_raw is not None else Decimal("0")
                _has_area_overrides = bool(biz.get("delivery_area_overrides"))
                session_row = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
                last_products = _session_last_products(session_row)
                _checkout_cart = _get_cart(session_row)

                if not _checkout_cart and not last_products:
                    reply = (
                        "উইশলিস্টে কোনো পণ্য নেই। 😊\n"
                        "প্রথমে পণ্য খুঁজুন, তারপর 'Add Wishlist' দিয়ে যোগ করুন।"
                    )
                    print(f"[REPLY] to={sender_psid} query={text!r} intent=checkout_intent:empty reply={reply!r}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return

                if not methods:
                    reply = _pending_reminder + (
                        "ধন্যবাদ আগ্রহের জন্য! 🙏\n"
                        "এই মুহূর্তে অর্ডার নেওয়ার ব্যবস্থা প্রস্তুত নেই। "
                        "দয়া করে পেজে সরাসরি মেসেজ করুন।"
                    )
                else:
                    method_lines = "\n".join(
                        f"• {(m.get('method') or '').capitalize() or 'Method'}: {m.get('number') or 'নম্বর নেই'}"
                        for m in methods if isinstance(m, dict)
                    )
                    summary_lines: list[str] = []
                    product_total = Decimal("0")
                    if _checkout_cart:
                        summary_lines.append("🛒 আপনার উইশলিস্ট")
                        for _ci in _checkout_cart:
                            _ci_price = Decimal(str(_ci.get("discount_price") or _ci.get("price") or 0))
                            _ci_qty = int(_ci.get("qty") or 1)
                            _ci_subtotal = _ci_price * _ci_qty
                            product_total += _ci_subtotal
                            _ci_line = f"পণ্য: {_ci.get('product_name')} — ৳{format_currency(_ci_price)}"
                            if _ci_qty > 1:
                                _ci_line += f" × {_ci_qty} = ৳{format_currency(_ci_subtotal)}"
                            summary_lines.append(_ci_line)
                        summary_lines.append("")
                    else:
                        _p0 = last_products[0]
                        unit_price = Decimal(str(_p0.get("discount_price") or _p0.get("price") or 0))
                        product_total = unit_price
                        summary_lines.append("🛒 আপনার অর্ডার")
                        summary_lines.append(f"পণ্য: {_p0.get('product_name')} — ৳{format_currency(unit_price)}")
                        if _p0.get("post_link"):
                            summary_lines.append(f"🔗 পোস্ট: {_p0['post_link']}")
                        summary_lines.append("")
                    _delivery_label = (
                        f"৳{format_currency(delivery_charge)} (এলাকাভেদে পরিবর্তন হতে পারে)"
                        if _has_area_overrides else f"৳{format_currency(delivery_charge)}"
                    )
                    _delivery_zones_text = ""
                    if _has_area_overrides:
                        _overrides = biz.get("delivery_area_overrides") or []
                        _zone_lines = "\n".join(
                            f"  • {ov.get('area', '?')}: ৳{format_currency(ov.get('charge', 0))}"
                            for ov in _overrides if isinstance(ov, dict)
                        )
                        if _zone_lines:
                            _delivery_zones_text = f"\n📍 ডেলিভারি চার্জ (এলাকাভেদে):\n{_zone_lines}\n"
                    if cod_on:
                        payable_line = (
                            f"💵 আগাম পরিশোধযোগ্য (ডেলিভারি চার্জ): {_delivery_label}\n"
                            f"বাকিটা ({format_currency(product_total)} টাকা) পণ্য হাতে পেয়ে পরিশোধ করবেন।"
                        )
                    else:
                        advance_amount = product_total + delivery_charge
                        payable_line = (
                            f"💵 আগাম পরিশোধযোগ্য মোট: ৳{format_currency(advance_amount)}\n"
                            f"(পণ্য ৳{format_currency(product_total)} + ডেলিভারি {_delivery_label})\n"
                            f"এই পেজে ক্যাশ-অন-ডেলিভারি চালু নেই — সম্পূর্ণ টাকা আগাম পাঠাতে হবে।"
                        )
                    reply = (
                        _pending_reminder
                        + (("\n".join(summary_lines) + "\n") if summary_lines else "")
                        + f"{payable_line}{_delivery_zones_text}\n\n"
                        + "নিচের যেকোনো একটি নম্বরে পাঠান:\n"
                        + f"{method_lines}\n\n"
                        + "পেমেন্ট সম্পন্ন হলে নিচের ফরমটি হুবহু কপি করে পূরণ করে পাঠান:\n\n"
                        + "Name: \nPhone: \nAddress: \nPayer Phone: \nTransaction ID: "
                    )
                print(f"[REPLY] to={sender_psid} query={text!r} intent=checkout_intent cod={cod_on} reply={reply!r}", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            else:  # product_search
                search_query = intent_result["normalized_query"]
                target_category = _detect_target_category(db, page.id, text)
                if target_category:
                    print(f"[CATEGORY ANCHOR] query={text!r} -> filter category={target_category!r}", flush=True)

                # Extract price constraints from the raw user message
                price_constraints = extract_price_constraints(text)
                min_price = price_constraints["min_price"]
                max_price = price_constraints["max_price"]
                has_budget = min_price is not None or max_price is not None

                # Fix 1B — Category switch: clear stale budget so oil budget doesn't filter sugar.
                # Only when no new budget is stated and a different category is detected.
                if target_category and not has_budget:
                    _prev_prods = _session_last_products(conversation_session_repo.get_for_psid(db, sender_psid, page.id))
                    _prev_cats = {(p.get("category") or "").lower() for p in _prev_prods} - {""}
                    if _prev_cats and target_category.lower() not in _prev_cats:
                        intent.clear_session_budget(db, sender_psid, page.id)
                        print(f"[BUDGET CLEAR] category switched to {target_category!r}", flush=True)

                # Gap 12 — if the message doesn't carry a budget, fall back to the
                # session-remembered budget from a previous turn. If a new budget IS
                # present, save it (overwriting any previous one).
                if has_budget:
                    intent.save_session_budget(db, sender_psid, page.id, min_price, max_price)
                    print(f"[PRICE FILTER] min={min_price} max={max_price} query={text!r}", flush=True)
                else:
                    _remembered = intent.get_session_budget(db, sender_psid, page.id)
                    if _remembered:
                        min_price = _remembered.get("min_price")
                        max_price = _remembered.get("max_price")
                        has_budget = min_price is not None or max_price is not None
                        if has_budget:
                            print(f"[PRICE FILTER] (from session) min={min_price} max={max_price} query={text!r}", flush=True)

                # Use pre-loaded search results if available (from Stage 1.5b), otherwise search
                if "search_results" in intent_result and intent_result["search_results"] and not has_budget:
                    result = {"results": intent_result["search_results"], "tier": "found"}
                else:
                    result = await search.search_products(
                        db, page.id, search_query,
                        category=target_category, limit=5,
                        min_price=min_price, max_price=max_price,
                    )

                convo_log.set_path(
                    f"intent:product_search:tier={result['tier']}"
                    + (f":cat={target_category}" if target_category else "")
                    + (f":budget_max={max_price}" if max_price else "")
                    + (f":budget_min={min_price}" if min_price else "")
                )

                # Build a budget label for messages (e.g. "under ৳400")
                def _budget_label():
                    if max_price and min_price:
                        return f"৳{format_currency(min_price)}–৳{format_currency(max_price)}"
                    if max_price:
                        return f"৳{format_currency(max_price)}-এর মধ্যে"
                    if min_price:
                        return f"৳{format_currency(min_price)}-এর উপরে"
                    return ""

                _WISHLIST_HINT = (
                    "\n\n💡 উইশলিস্টে যোগ করতে কপি করুন:\n"
                    "Add Wishlist\n\n"
                    "অর্ডার দিতে কপি করুন:\n"
                    "Place Order"
                )

                if result["tier"] == "choose":
                    names = "\n".join(
                        f"- {p['product_name']} ({_price_line(p)})" + (f"\n  🔗 {p['post_link']}" if p.get("post_link") else "")
                        for p in result["results"]
                    )
                    if has_budget:
                        bl = _budget_label()
                        reply = _t(
                            lang,
                            f"হ্যাঁ, {bl} আমাদের কাছে আছে! 😊\n{names}\n\nকোনটা চান?" + _WISHLIST_HINT,
                            f"Yes! Here's what we have {bl}:\n{names}\n\nWhich one would you like?" + _WISHLIST_HINT,
                        )
                    else:
                        reply = _t(
                            lang,
                            f"হ্যাঁ, আমাদের কাছে আছে! 😊 এই মুহূর্তে পাওয়া যাচ্ছে:\n{names}\n\nকোনটা চান, বা আপনার বাজেট বলুন?" + _WISHLIST_HINT,
                            f"Yes, we have it! 😊 Here's what's available:\n{names}\n\nWhich one would you like, or tell us your budget?" + _WISHLIST_HINT,
                        )
                    intent.set_last_search_results(db, sender_psid, page.id, result["results"])

                elif result["tier"] == "found":
                    p = result["results"][0]
                    if has_budget:
                        bl = _budget_label()
                        header = _t(lang, f"{bl} পাওয়া গেছে ✅", f"Found within {bl} ✅")
                    else:
                        header = _t(lang, "হ্যাঁ! আমরা এটি পেয়েছি ✅", "Yes! We have this ✅")
                    reply = _build_product_reply(p, header, lang) + _WISHLIST_HINT
                    intent.set_last_search_results(db, sender_psid, page.id, result["results"])

                elif result["tier"] == "similar":
                    p = result["results"][0]
                    # Gap 6 — "similar" means close match found, not that the product is
                    # unavailable. Old template "এই মুহূর্তে ঠিক এটি নেই" was factually wrong
                    # when the product IS in stock (e.g. "পেঁয়াজ" → "Onion / Deshi Piyaj").
                    header = _t(
                        lang,
                        "এটা কি খুঁজছেন? 🔍",
                        "Is this what you're looking for? 🔍",
                    )
                    reply = _build_product_reply(p, header, lang) + _WISHLIST_HINT
                    intent.set_last_search_results(db, sender_psid, page.id, result["results"])

                else:  # tier == "none"
                    # Gap 4: budget-only query — customer asked for products within a
                    # price range without naming a specific product. Surface cheapest
                    # options from the full catalog instead of "not found".
                    _is_budget_only = has_budget and not search_query.strip()
                    if _is_budget_only:
                        _cheap = product_repo.find_cheapest_for_page(db, page.id, max_price=max_price, limit=5)
                        if _cheap:
                            bl = _budget_label()
                            _cheap_lines = "\n".join(
                                f"- {p.product_name} (৳{format_currency(p.discount_price if p.discount_price else p.price)})"
                                + (" 🎉" if p.discount_price else "")
                                for p in _cheap
                            )
                            reply = _t(
                                lang,
                                f"{bl} আমাদের কাছে এগুলো পাওয়া যাচ্ছে:\n{_cheap_lines}\n\nকোনটা চান?" + _WISHLIST_HINT,
                                f"Here's what we have {bl}:\n{_cheap_lines}\n\nWhich one would you like?" + _WISHLIST_HINT,
                            )
                            _cheap_dicts = [
                                {"id": str(p.id), "product_name": p.product_name,
                                 "price": float(p.price),
                                 "discount_price": float(p.discount_price) if p.discount_price else None,
                                 "post_link": p.post_link}
                                for p in _cheap
                            ]
                            intent.set_last_search_results(db, sender_psid, page.id, _cheap_dicts)
                            convo_log.set_path(f"intent:product_search:tier=none:budget_catalog_dump")
                        else:
                            bl = _budget_label()
                            # Show the cheapest item we DO have so the customer has a reference
                            _any_cheap = product_repo.find_cheapest_for_page(db, page.id, limit=1)
                            if _any_cheap:
                                _p = _any_cheap[0]
                                _ep = _p.discount_price or _p.price
                                reply = _t(
                                    lang,
                                    f"দুঃখিত, {bl} কোনো পণ্য নেই। আমাদের সবচেয়ে সাশ্রয়ী পণ্য: {_p.product_name} — ৳{format_currency(_ep)}। বাজেট একটু বাড়ালে হয়তো হবে? 😊",
                                    f"Sorry, nothing within {bl}. Our cheapest item is {_p.product_name} at ৳{format_currency(_ep)}. Would a slightly higher budget work? 😊",
                                )
                            else:
                                reply = _t(lang, "এই মুহূর্তে কোনো পণ্য পাওয়া যাচ্ছে না। 😊", "No products available right now. 😊")
                            convo_log.set_path(f"intent:product_search:tier=none:budget_none")
                    else:
                        # Named-product miss — check if product exists outside budget first
                        budget_fallback_result = None
                        if has_budget:
                            budget_fallback_result = await search.search_products(
                                db, page.id, search_query, category=target_category, limit=5
                            )

                        if has_budget and budget_fallback_result and budget_fallback_result["tier"] != "none":
                            # Product exists but not within budget — show what IS available
                            bl = _budget_label()
                            out_names = "\n".join(
                                f"- {p['product_name']} ({_price_line(p)})"
                                for p in budget_fallback_result["results"]
                            )
                            reply = _t(
                                lang,
                                f"দুঃখিত, {bl} কোনো পণ্য পাওয়া যাচ্ছে না। তবে আমাদের কাছে আছে:\n{out_names}\n\nবাজেট একটু বাড়ালে হয়তো হবে? 😊",
                                f"Sorry, nothing found {bl}. But we do have:\n{out_names}\n\nWould a slightly higher budget work? 😊",
                            )
                            intent.set_last_search_results(db, sender_psid, page.id, budget_fallback_result["results"])
                            convo_log.set_path(f"intent:product_search:tier=none:budget_exceeded")
                        else:
                            # No products at all — try category upsell then catalog summary
                            category_items = []
                            if target_category:
                                category_items = product_service.list_products_by_category(
                                    db, page.id, target_category, limit=6
                                )

                            if category_items:
                                lines = "\n".join(
                                    f"- {p.product_name} (৳{format_currency(p.discount_price if p.discount_price else p.price)})" + (" 🎉" if p.discount_price else "") for p in category_items
                                )
                                reply = (
                                    f"ঠিক এই পণ্যটি আমাদের কাছে নেই, তবে {target_category} ক্যাটাগরিতে আমাদের কাছে আছে:\n"
                                    f"{lines}\n\nএর মধ্যে কিছু আপনার কাজে আসবে?"
                                )
                                convo_log.set_path(f"intent:product_search:tier=none:cat_upsell={target_category}")
                            else:
                                catalog_summary = _get_catalog_summary(db, page.id)
                                reply = (
                                    f"এই মুহূর্তে এই পণ্যটি আমাদের কাছে নেই, তবে দুঃখিত হবেন না! 😊\n\n"
                                    f"{catalog_summary}\n\n"
                                    f"এর মধ্যে থেকে কিছু খুঁজছেন কি, বলুন সাহায্য করি!"
                                )

            print(f"[REPLY] to={sender_psid} query={text!r} intent={intent_result['intent']} reply={reply!r}", flush=True)
            await send_text_message(sender_psid, reply, page_id, access_token)
            return

        # CASE C — postback (unchanged)
        if event.get("postback"):
            payload = event["postback"].get("payload")
            await send_text_message(sender_psid, f"Postback received: {payload}", page_id, access_token)
    except Exception as _exc:
        print(f"[UNHANDLED ERROR] psid={sender_psid} page={page_id} error={_exc}\n{traceback.format_exc()}", flush=True)
        if sender_psid and _err_access_token:
            try:
                await send_text_message(
                    sender_psid,
                    "দুঃখিত! 🙏 একটু সমস্যা হয়েছে। আবার চেষ্টা করুন।",
                    page_id, _err_access_token,
                )
            except Exception:
                pass
    finally:
        db.close()
