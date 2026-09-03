from decimal import Decimal
from datetime import datetime, timedelta
from difflib import SequenceMatcher
import json
import os
import re
import traceback
import uuid

import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.attributes import flag_modified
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
from app.constants import SubscriptionState, OrderStatus
from app.modules.customers.repositories import orders_repo
from app.integrations import order_lookup_cache, top_selling_cache, wishlist_cache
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
    """Persist cart to session_context and mirror to Redis (C2)."""
    if not session_row:
        return
    ctx = dict(session_row.session_context or {})
    ctx["cart"] = cart
    session_row.session_context = ctx
    flag_modified(session_row, "session_context")
    try:
        db.commit()
    except Exception:
        db.rollback()
        return
    wishlist_cache.set_cart(session_row.page_id, session_row.psid, cart)


def _sort_choose_results(db, page_id, results: list[dict], limit: int = 5) -> tuple[list[dict], bool]:
    """D4 — pick the top `limit` results for a tier="choose" reply.

    If any of the candidate products has `sold_count > 0` (i.e. appears in
    the page's cached top-selling list), sort by (top-selling rank asc, price
    asc) and return `used_top_selling=True` so the caller renders the
    "🔥 best-sellers" header. Otherwise fall back to price-asc — same
    behavior as before D4, for pages with no confirmed sales yet.
    """
    if not results:
        return [], False

    ids = top_selling_cache.get(page_id)
    if ids is None:
        rows = product_repo.top_selling_for_page(db, page_id, limit=100)
        ids = [str(r.id) for r in rows if (r.sold_count or 0) > 0]
        top_selling_cache.set_ids(page_id, ids)

    def _price(p: dict) -> float:
        return float(p.get("discount_price") or p.get("price") or 0)

    rank = {pid: idx for idx, pid in enumerate(ids)}
    overlap = [p for p in results if str(p.get("id") or "") in rank]

    if overlap:
        sorted_hits = sorted(overlap, key=lambda p: (rank[str(p["id"])], _price(p)))
        # Fill remaining slots with non-selling matches by price
        remaining = sorted(
            (p for p in results if str(p.get("id") or "") not in rank),
            key=_price,
        )
        return (sorted_hits + remaining)[:limit], True

    return sorted(results, key=_price)[:limit], False


def _serialize_product(row) -> dict:
    """Common dict shape for a product row when we need to store it in
    last_search_results / cart and pass it to the reply builders."""
    return {
        "id": str(row.id),
        "product_name": row.product_name,
        "category": row.category,
        "price": float(row.price) if row.price is not None else None,
        "discount_price": float(row.discount_price) if row.discount_price is not None else None,
        "stock": row.stock or 0,
        "post_link": row.post_link,
    }


async def _reply_with_direct_product(
    db, page, sender_psid: str, page_id: str, access_token: str, p: dict, header: str, log_tag: str,
) -> None:
    """B1 — shared body for the two direct-resolver paths (URL and exact
    name). Sets last_search_results, checks the wishlist, and either surfaces
    the current cart state (avoids silent duplicate adds) or renders the
    product card. Sends the reply and returns."""
    convo_log.set_path(f"intent:product_search:tier=found:{log_tag}")
    intent.get_or_update_session(db, sender_psid, page.id, "product_search")
    intent.set_last_search_results(db, sender_psid, page.id, [p])
    _row = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
    _cart = _get_cart(_row)
    _existing = next((c for c in _cart if c.get("id") == p["id"]), None)
    if _existing:
        _qty = _existing.get("qty", 1)
        reply = (
            f"এই পণ্যটি ইতিমধ্যে আপনার উইশলিস্টে আছে (×{_qty})।\n\n"
            f"🛒 উইশলিস্ট ({len(_cart)} টি পণ্য):\n"
            + _format_wishlist_summary(_cart)
            + f"\n\nপরিমাণ পরিবর্তন করতে লিখুন: {p['product_name']} (নতুন_সংখ্যা)\n"
            + f"উইশলিস্ট থেকে সরাতে লিখুন: {p['product_name']} (0)\n"
            + "'Place Order' লিখে অর্ডার দিন।"
        )
    else:
        reply = _build_product_reply(p, header)
    print(f"[REPLY] to={sender_psid} intent=product_search:tier=found({log_tag}) reply={reply!r}", flush=True)
    await send_text_message(sender_psid, reply, page_id, access_token)


def _wishlist_fuzzy_match(cart: list[dict], query: str, threshold: float = 0.75) -> dict | None:
    """C4 — return the cart item whose product_name best matches `query`
    (SequenceMatcher ratio ≥ threshold), or None. Substring match on the
    lowercased name short-circuits with the highest score."""
    if not cart or not query:
        return None
    from difflib import SequenceMatcher  # noqa: PLC0415
    q = query.strip().lower()
    best: tuple[float, dict] | None = None
    for item in cart:
        name = (item.get("product_name") or "").strip().lower()
        if not name:
            continue
        if q in name or name in q:
            score = 1.0
        else:
            score = SequenceMatcher(None, q, name).ratio()
        if score >= threshold and (best is None or score > best[0]):
            best = (score, item)
    return best[1] if best else None


def _clear_cart(db, session_row) -> None:
    """Remove cart from session_context after order is placed. Also drops the
    Redis mirror — the cart is no longer pending, it became an order."""
    if not session_row or not session_row.session_context:
        return
    ctx = dict(session_row.session_context)
    ctx.pop("cart", None)
    session_row.session_context = ctx
    try:
        db.commit()
    except Exception:
        db.rollback()
        return
    wishlist_cache.invalidate(session_row.page_id, session_row.psid)


# Customer-facing order code — 11 numeric digits. Every candidate that matches
# this regex is Luhn-validated before we touch the DB (see order_code.py).
_ORDER_CODE_RE = re.compile(r"\b(\d{11})\b")

# Exact-phrase triggers — only these two strings open the wishlist/order paths.
# No Bangla equivalents, no synonyms, no fuzzy matching. The customer reads the
# copy-paste prompt under every product reply and sends the phrase verbatim.
_WISHLIST_ADD_RE = re.compile(r"\badd\s+wishlist\b", re.IGNORECASE)
_PLACE_ORDER_RE = re.compile(r"\bplace\s+order\b", re.IGNORECASE)
# Stage-0 wishlist quantity update: "ProductName (N)" — N is a non-negative integer.
# Matched per line so multi-line messages can update several items at once.
_WISHLIST_QTY_RE = re.compile(r"^(.+?)\s*\((\d+)\)\s*$")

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
    reject_line = (
        f"কারণ: {order.admin_note}\n"
        if order.status == OrderStatus.REJECTED and order.admin_note else ""
    )
    if order.items:
        items_text = "পণ্যসমূহ:\n" + "\n".join(
            f"  • {item.product_name} — ৳{format_currency(item.price)}"
            + (f" × {item.quantity}" if item.quantity and item.quantity > 1 else "")
            for item in order.items
        ) + "\n"
    else:
        items_text = ""
    return (
        f"🧾 অর্ডার আইডি: {order.order_code}\n"
        f"{items_text}"
        f"স্ট্যাটাস: {status_bn}\n"
        f"{reject_line}"
        f"মোট: ৳{format_currency(order.total_price)}"
    )
from app.modules.pages.services.business_types import build_description

# Canned Bangla reply used when the LLM pre-flight gate blocks a page (LLM disabled,
# no products uploaded yet, etc.). Matches the tone of other in-app apology messages.
GATED_REPLY_BN = "দুঃখিত, এই মুহূর্তে আমরা আপনার বার্তার উত্তর দিতে পারছি না। শীঘ্রই আবার চেষ্টা করুন।"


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
        if acc and acc.subscription_state == SubscriptionState.GRACE and acc.grace_started_at:
            from datetime import datetime
            window = global_config.grace_period_days(db)
            elapsed = (datetime.utcnow() - acc.grace_started_at).days
            days_left = max(0, window - elapsed)
        return global_config.grace_message_bangla(db, days_left)
    return GATED_REPLY_BN


def _hard_delete_if_grace_expired(db, page: models.Page) -> bool:
    """If the page's grace window has fully elapsed, wipe it inline. Returns
    True when a delete happened so the caller replies "subscription_inactive"
    instead of "subscription_grace". Same rule as
    subscription_lifecycle_service.sweep_lifecycle's GRACE branch, driven off
    the request that would otherwise be served."""
    from app.core import global_config
    from app.modules.billing.services import page_account_service
    from app.modules.billing.repositories import hard_delete_repo
    from app.integrations import subscription_cache

    acc = page_account_service.get_for_page(db, page.id)
    if acc is None or acc.subscription_state != SubscriptionState.GRACE or not acc.grace_started_at:
        return False
    window = timedelta(days=global_config.grace_period_days(db))
    if (datetime.utcnow() - acc.grace_started_at) < window:
        return False
    hard_delete_repo.wipe_for_page(db, page.id)
    subscription_cache.invalidate(page.id)
    return True


def _llm_gate_check(db, page: models.Page) -> tuple[bool, str]:
    """Return (ok, reason). Runs BEFORE any LLM/embedding call in the webhook.
    Reads a cached snapshot (Redis) of PageAccount so the hot path skips
    Postgres, and does the `active → grace` bookkeeping inline the first
    time expiry is detected — no scheduler dependence. Grace-window hard-
    delete is also inline: the first request to arrive after the window ends
    triggers the wipe."""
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
        if _hard_delete_if_grace_expired(db, page):
            return False, "subscription_inactive"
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
        if acc is not None and acc.subscription_state != SubscriptionState.GRACE:
            acc.subscription_state = SubscriptionState.GRACE
            acc.grace_started_at = datetime.utcnow()
        if page.llm_enabled:
            page.llm_enabled = False
        db.commit()
        subscription_cache.invalidate(page.id)
        return False, "subscription_grace"

    return True, "ok"

async def _answer_business_info_query(page: models.Page, user_question: str) -> str:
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
গ্রাহক যে ভাষায়ই লিখুক না কেন, সর্বদা বাংলায় উত্তর দিন।
উত্তর সর্বোচ্চ ৩০০ অক্ষরের মধ্যে রাখুন। একটি বার্তায় সংক্ষিপ্তভাবে উত্তর দিন।"""

    user_message = f"""Business Information:
{json.dumps(business_info, indent=2, ensure_ascii=False)}

Customer Question: {user_question}"""

    try:
        client = get_client()

        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            temperature=0.3,
            max_tokens=200,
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
ATTACHMENT_REDIRECT_REPLY = "ছবি বা ফাইলের বদলে লিখে বলুন কী খুঁজছেন — যেমন পণ্যের নাম বা ধরন। এতে আমরা আরও দ্রুত সাহায্য করতে পারব! 😊"

WISHLIST_HINT = (
    "\n\n💡 উইশলিস্টে যোগ করতে কপি করুন:\n"
    "Add Wishlist\n\n"
    "অর্ডার দিতে কপি করুন:\n"
    "Place Order"
)

# One place to change the empty-cart guidance across every checkout path
# (Place Order, checkout_intent, order-form submission).
EMPTY_CART_REPLY = (
    "উইশলিস্টে কোনো পণ্য নেই। 😊\n"
    "প্রথমে পণ্য খুঁজুন, তারপর 'Add Wishlist' দিয়ে যোগ করুন।"
)
EMPTY_CART_REPLY_ON_FORM = (
    "উইশলিস্টে কোনো পণ্য নেই। 😊\n"
    "প্রথমে পণ্য খুঁজুন, 'Add Wishlist' দিয়ে যোগ করুন, তারপর ফরম পাঠান।"
)

_MSG_CHAR_LIMIT = 1900  # Facebook Messenger hard limit is 2000; stay under it


def _split_message(text: str) -> list[str]:
    """Split text into chunks that fit within Facebook's 2000-char message limit.
    Splits on newlines first, then falls back to hard cut at the limit."""
    if len(text) <= _MSG_CHAR_LIMIT:
        return [text]
    chunks = []
    current = ""
    for line in text.split("\n"):
        candidate = (current + "\n" + line).lstrip("\n")
        if len(candidate) <= _MSG_CHAR_LIMIT:
            current = candidate
        else:
            if current:
                chunks.append(current)
            # If a single line exceeds the limit, hard-cut it
            while len(line) > _MSG_CHAR_LIMIT:
                chunks.append(line[:_MSG_CHAR_LIMIT])
                line = line[_MSG_CHAR_LIMIT:]
            current = line
    if current:
        chunks.append(current)
    return chunks or [text[:_MSG_CHAR_LIMIT]]


async def send_text_message(recipient_psid: str, message_text: str, page_id: str, access_token: str) -> dict:
    """Send a text message to a Messenger user via the Send API, using the
    page credentials resolved from the DB for the page that received the event.
    Messages longer than 1900 chars are automatically split into multiple sends."""
    url = f"https://graph.facebook.com/v25.0/{page_id}/messages"
    chunks = _split_message(message_text)
    last_result: dict = {}

    for chunk in chunks:
        payload = {
            "recipient": {"id": recipient_psid},
            "messaging_type": "RESPONSE",
            "message": {"text": chunk},
        }
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.post(url, params={"access_token": access_token}, json=payload)
        except Exception as e:
            print(f"[SEND ERROR] to={recipient_psid} exception={e}", flush=True)
            return {"error": str(e)}

        if resp.status_code == 200:
            last_result = resp.json()
            print(f"[SEND OK] to={recipient_psid} message_id={last_result.get('message_id')}", flush=True)
            convo_log.record_outbound(chunk, kind="text")
            _log_outbound_if_enabled(page_id, recipient_psid, chunk)
            _decrement_message_count(page_id)
        else:
            print(f"[SEND ERROR] to={recipient_psid} status={resp.status_code} body={resp.text}", flush=True)
            convo_log.record_outbound(chunk, kind="text", extra={"send_error": resp.text, "status": resp.status_code})
            return {"error": resp.text}

    return last_result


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


def _price_line(p: dict) -> str:
    """Return a single-line price display for a product in a list.
    Shows discounted price with strikethrough of original when a discount exists."""
    if p.get("discount_price"):
        return f"৳{format_currency(p['discount_price'])} ~~৳{format_currency(p['price'])}~~ 🎉"
    return f"৳{format_currency(p['price'])}"


def _build_product_reply(p: dict, header: str) -> str:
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


def _get_catalog_summary(db, page_id) -> str:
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


def _fuzzy_match_cart_item(cart: list[dict], name: str, threshold: float = 0.75) -> dict | None:
    """Return the cart item whose product_name best matches `name`, or None.

    Tries exact match first (free), then substring containment, then
    SequenceMatcher ratio — so common cases never pay the ratio cost."""
    needle = name.strip().lower()
    best_item: dict | None = None
    best_ratio = 0.0
    for item in cart:
        haystack = (item.get("product_name") or "").lower()
        if haystack == needle:
            return item
        if needle in haystack or haystack in needle:
            return item
        ratio = SequenceMatcher(None, needle, haystack).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_item = item
    return best_item if best_ratio >= threshold else None


def _cart_add_product(db, session_row, product: dict, qty: int = 1) -> tuple[list[dict], bool]:
    """Add a product to the session cart.

    Returns (cart, was_added). was_added=False means the item was already in
    the cart; qty is NOT incremented in that case — caller should prompt the
    customer to use the Wishlist Command Protocol to adjust quantity.
    """
    cart = _get_cart(session_row)
    existing_idx = next(
        (i for i, c in enumerate(cart) if c.get("id") == product.get("id")), None
    )
    if existing_idx is not None:
        _save_cart(db, session_row, cart)
        return cart, False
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
    return cart, True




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
                    await _reply_with_direct_product(
                        db, page, sender_psid, page_id, access_token,
                        _serialize_product(_linked),
                        header="আপনার লিংকের পণ্য পেয়েছি ✅",
                        log_tag="url",
                    )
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
            reply = ATTACHMENT_REDIRECT_REPLY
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
            # greeting / small talk. On a complete parse we materialise a
            # self-describing Order (S8.C6 shape) in status
            # `awaiting_admin_review` and ack the customer; on a partial
            # parse we resend the template with the missing fields called out.
            _parsed_form = orders.try_parse_order_form(text)
            _has_form_signal = bool(_parsed_form) and any(
                _parsed_form.get(k) for k in ("transaction_id", "payer_phone", "address")
            )
            if _has_form_signal:
                _labels = {
                    "customer_name": "Name",
                    "phone": "Phone",
                    "address": "Address",
                    "payer_phone": "Payer Phone",
                    "transaction_id": "Transaction ID",
                }
                missing = [k for k in orders.REQUIRED_FORM_FIELDS if not _parsed_form.get(k)]
                bad_phones = orders.invalid_phone_fields(_parsed_form)
                if bad_phones:
                    bad_str = ", ".join(_labels[k] for k in bad_phones)
                    reply = (
                        f"{bad_str} ফিল্ডে ফোন নম্বরটি ঠিক নেই। 🙏\n"
                        "প্রতিটি ফোন নম্বর ঠিক ১১ সংখ্যার হতে হবে (যেমন: 01712345678)।\n\n"
                        "Name: \nPhone: \nAddress: \nPayer Phone: \nTransaction ID: "
                    )
                    print(f"[S8.M10] Form invalid phones={bad_phones} psid={sender_psid}", flush=True)
                elif missing:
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

                        # Order is always built from the wishlist cart. Empty
                        # cart at this stage means the customer cleared items
                        # between requesting the form and submitting it —
                        # reject rather than fall back to last_search_results.
                        _session_row_for_order = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
                        _order_cart = _get_cart(_session_row_for_order)
                        _delivery = Decimal(str(charge)) if charge is not None else Decimal("0")

                        if not _order_cart:
                            reply = EMPTY_CART_REPLY_ON_FORM
                            print(f"[S8.M10] Form submitted with empty cart psid={sender_psid} — rejected", flush=True)
                            await send_text_message(sender_psid, reply, page_id, access_token)
                            return

                        _cart_subtotal = sum(
                            Decimal(str(ci.get("discount_price") or ci.get("price") or 0))
                            * int(ci.get("qty") or 1)
                            for ci in _order_cart
                        )
                        total = _cart_subtotal + _delivery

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
                            status=OrderStatus.AWAITING_ADMIN_REVIEW,
                        )
                        db.add(new_order)
                        db.flush()  # need new_order.id before linking items
                        for _ci in _order_cart:
                            _ci_price = Decimal(str(_ci.get("discount_price") or _ci.get("price") or 0))
                            db.add(models.OrderItem(
                                order_id=new_order.id,
                                product_id=uuid.UUID(_ci["id"]) if _ci.get("id") else None,
                                product_name=_ci.get("product_name") or "Unknown product",
                                price=_ci_price,
                                quantity=int(_ci.get("qty") or 1),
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
                            _clear_cart(db, _session_row_for_order)
                            order_lookup_cache.invalidate_for_psid(page.id, sender_psid)
                            print(
                                f"[S8.M10] Order created id={new_order.id} psid={sender_psid} "
                                f"page={page.id} txn={_txn!r} "
                                f"payer_phone={_parsed_form.get('payer_phone')!r} charge={charge}",
                                flush=True,
                            )
                            reply = (
                                f"ধন্যবাদ! 🙏 আপনার অর্ডার পেয়েছি।\n"
                                f"📦 অর্ডার আইডি: {new_order.order_code}\n\n"
                                "আমাদের টিম পেমেন্ট যাচাই করে অর্ডার নিশ্চিত করবে — সাধারণত ২৪ ঘন্টার মধ্যে।\n"
                                "নিশ্চিত হলে ডেলিভারি সময় ও ঠিকানা জানানো হবে। 😊"
                            )
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            # LLM query rewriter. Runs BEFORE follow-up matcher + intent
            # classifier so pronoun-heavy queries like "এটার ছোট সাইজ" resolve
            # to a standalone English search query. Internal skip conditions
            # in query_rewriter._should_rewrite mean no LLM cost when there's
            # nothing to resolve (no session yet, empty recent_turns, etc.).
            text_for_search, rewriter_fired = await query_rewriter.rewrite_query(
                db, page.id, session_row, text,
            )
            if rewriter_fired:
                print(
                    f"[QUERY_REWRITER] psid={sender_psid} raw={text!r} rewritten={text_for_search!r}",
                    flush=True,
                )

            # B1 — append the current inbound turn to session.recent_turns so
            # the NEXT message's rewriter has more context. Cap at last 3.
            # Appends only when a session row exists (created lazily by intent
            # classification on first message from a PSID).
            if session_row is not None:
                _turns = list(session_row.recent_turns or [])[-3:]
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
                intent.get_or_update_session(db, sender_psid, page.id, "product_search")
                p = followup_result["results"][0]
                reply = _build_product_reply(p, "হ্যাঁ! আমরা এটি পেয়েছি ✅")
                # Deliberately do NOT overwrite last_search_results here — it must keep
                # holding the ORIGINAL multi-item list so a later "expensive" after "cheap"
                # still resolves against all the original options, not just the one just shown.
                print(f"[REPLY] to={sender_psid} query={text!r} intent=followup reply={reply!r}", flush=True)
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
                elif len(_ws_last) > 1:
                    reply = (
                        "একাধিক পণ্য দেখানো হয়েছে। কোনটা চান তার সঠিক নাম লিখুন, তারপর 'Add Wishlist' বলুন।\n"
                        "যেমন: Fish - Rui (1.5kg/L) টাইপ করুন — তারপর Add Wishlist"
                    )
                else:
                    _to_add = _ws_last[0]
                    _updated_cart, _was_added = _cart_add_product(db, _ws_row, _to_add)
                    _p_price = format_currency(_to_add.get("discount_price") or _to_add.get("price") or 0)
                    _cart_help = (
                        "\n\n✏️ পরিমাণ বাড়াতে/কমাতে লিখুন: পণ্যের নাম (সংখ্যা)  যেমন: Juice - Mango (3)\n"
                        "🗑️ সরাতে লিখুন: পণ্যের নাম (0)  যেমন: Juice - Mango (0)"
                    )
                    if _was_added:
                        reply = (
                            f"✅ {_to_add['product_name']} (৳{_p_price}) উইশলিস্টে যোগ হয়েছে!\n\n"
                            f"🛒 উইশলিস্ট ({len(_updated_cart)} টি পণ্য):\n"
                            + _format_wishlist_summary(_updated_cart)
                            + _cart_help
                            + "\n\nআরও পণ্য খুঁজুন, বা 'Place Order' লিখে অর্ডার দিন।"
                        )
                    else:
                        _existing_qty = next(
                            (c.get("qty", 1) for c in _updated_cart if c.get("id") == _to_add.get("id")), 1
                        )
                        reply = (
                            f"এই পণ্যটি ইতিমধ্যে উইশলিস্টে আছে (×{_existing_qty})।\n"
                            f"পরিমাণ পরিবর্তন করতে লিখুন: {_to_add['product_name']} (নতুন_সংখ্যা)\n"
                            f"উইশলিস্ট থেকে সরাতে লিখুন: {_to_add['product_name']} (0)"
                        )
                print(f"[REPLY] to={sender_psid} query={text!r} intent=wishlist_add reply={reply!r}", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            # "Place Order" — the only explicit trigger for the payment/order form.
            if _PLACE_ORDER_RE.search(text or ""):
                convo_log.set_path("intent:place_order")
                _po_row = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
                _po_cart = _get_cart(_po_row)
                if not _po_cart:
                    # Strict: no fallback to last_search_results. The wishlist
                    # must be non-empty to place an order, so the customer
                    # explicitly confirms every item they're buying.
                    reply = EMPTY_CART_REPLY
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
                if _pending is not None and _pending.status == OrderStatus.AWAITING_ADMIN_REVIEW:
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
                    summary_lines: list[str] = ["🛒 আপনার উইশলিস্ট"]
                    product_total = Decimal("0")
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
                    intent.get_or_update_session(db, sender_psid, page.id, "product_search")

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
                    _WL_CHOOSE_HINT = (
                        "\n\n💡 পণ্য যোগ করতে লিখুন: পণ্যের নাম (পরিমাণ)  যেমন: Fish - Rui (1.5kg/L) (2)\n"
                        "অর্ডার দিতে কপি করুন:\n"
                        "Place Order"
                    )
                    bl = _bl()
                    if _budget_result["tier"] in ("found", "choose", "similar"):
                        if _budget_result["tier"] == "choose":
                            _bl_sorted, _bl_used_top = _sort_choose_results(db, page.id, _budget_result["results"], limit=5)
                            names = "\n".join(
                                f"- {p['product_name']} ({_price_line(p)})" + (f"\n  🔗 {p['post_link']}" if p.get("post_link") else "")
                                for p in _bl_sorted
                            )
                            _bl_header = "🔥 বেশি বিক্রি হচ্ছে:" if _bl_used_top else f"হ্যাঁ, {bl} আমাদের কাছে আছে! 😊"
                            reply = f"{_bl_header}\n{names}\n\nকোনটা চান?" + _WL_CHOOSE_HINT
                            intent.set_last_search_results(db, sender_psid, page.id, _bl_sorted)
                        else:
                            p = _budget_result["results"][0]
                            reply = _build_product_reply(p, f"{bl} পাওয়া গেছে ✅") + _WL_HINT
                            intent.set_last_search_results(db, sender_psid, page.id, _budget_result["results"])
                    else:
                        reply = f"দুঃখিত, {bl} এই মুহূর্তে কোনো পণ্য পাওয়া যাচ্ছে না। বাজেট একটু বাড়ালে আরও অপশন দেখাতে পারব! 😊"

                    print(f"[REPLY] to={sender_psid} query={text!r} intent=budget_followup reply={reply!r}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return

            # C1 — unified 11-digit lookup. Every \d{11} token is checked
            # against BOTH order_code and customer_phone/payer_phone in a
            # single query, scoped to (page, psid). Luhn no longer gates
            # input: an 11-digit phone won't Luhn-validate but IS a valid
            # lookup key. Redis-cached (5 min); invalidated on order create
            # and any status change.
            for _candidate in _ORDER_CODE_RE.findall(text or ""):
                _cached_reply = order_lookup_cache.get(page.id, sender_psid, _candidate)
                if _cached_reply is not None:
                    convo_log.set_path("intent:order_status_lookup:cache_hit")
                    print(f"[REPLY] to={sender_psid} query={text!r} intent=order_status_lookup(cache) token={_candidate}", flush=True)
                    await send_text_message(sender_psid, _cached_reply, page_id, access_token)
                    return
                _order = orders_repo.find_by_code_or_phone(db, page.id, sender_psid, _candidate)
                if _order is not None:
                    convo_log.set_path("intent:order_status_lookup")
                    reply = _format_order_status_reply(_order) + "\n\nআর কিছু সাহায্য করতে পারি? 😊"
                    order_lookup_cache.set_reply(page.id, sender_psid, _candidate, reply)
                    print(f"[REPLY] to={sender_psid} query={text!r} intent=order_status_lookup order={_order.order_code} reply={reply!r}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return
            # No 11-digit token matched an order or phone — fall through so
            # a bare-digit message hits the digit guard (Section 14) with a
            # neutral prompt asking for a valid order id or phone number.

            # ── Stage 0a: Wishlist quantity update / add with qty ──────────────
            # Handles "ProductName (N)" before the LLM. Fires regardless of
            # whether the cart is empty so users can type "Item (5)" to both add
            # and set quantity in one step. Per-line matching lets a single
            # message update several items at once.
            _wq_cart = _get_cart(session_row)
            _wq_lines_matched: list[tuple[str, int]] = []
            for _wq_line in (text or "").strip().splitlines():
                _wq_m = _WISHLIST_QTY_RE.match(_wq_line.strip())
                if _wq_m:
                    _wq_lines_matched.append((_wq_m.group(1).strip(), int(_wq_m.group(2))))

            if _wq_lines_matched:
                _wq_updates: list[tuple[dict, int]] = []
                _wq_adds: list[tuple[str, int]] = []
                for _wq_name, _wq_qty in _wq_lines_matched:
                    _wq_item = _fuzzy_match_cart_item(_wq_cart, _wq_name) if _wq_cart else None
                    if _wq_item:
                        _wq_updates.append((_wq_item, _wq_qty))
                    elif _wq_qty > 0:
                        _wq_adds.append((_wq_name, _wq_qty))

                # If all matched lines are qty=0 and none are in cart, stop here
                if not _wq_updates and not _wq_adds and _wq_lines_matched:
                    reply = "এই পণ্যটি আপনার উইশলিস্টে নেই।"
                    convo_log.set_path("intent:wishlist_update:not_in_cart")
                    print(f"[REPLY] to={sender_psid} query={text!r} intent=wishlist_update:not_in_cart reply={reply!r}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return

                _wq_did_something = False

                for _wq_item, _wq_qty in _wq_updates:
                    _wq_id = _wq_item.get("id")
                    if _wq_qty == 0:
                        _wq_cart = [c for c in _wq_cart if c.get("id") != _wq_id]
                    else:
                        for c in _wq_cart:
                            if c.get("id") == _wq_id:
                                c["qty"] = _wq_qty
                                break
                    _wq_did_something = True

                for _wq_name, _wq_qty in _wq_adds:
                    _wq_search = await search.search_products(db, page.id, _wq_name, limit=6)
                    _wq_found_ok = False
                    _wq_results = _wq_search.get("results") or []

                    # Filter to only results whose name is a close match to the query
                    _wq_close = [
                        p for p in _wq_results
                        if SequenceMatcher(None, _wq_name.lower(), (p.get("product_name") or "").lower()).ratio() >= 0.65
                    ]

                    if len(_wq_close) > 1:
                        # Multiple close matches → ask user to pick the exact one
                        _wq_opts = "\n".join(
                            f"• {p['product_name']} ({_price_line(p)})"
                            for p in sorted(_wq_close, key=lambda p: float(p.get("discount_price") or p.get("price") or 0))[:5]
                        )
                        reply = (
                            f"'{_wq_name}' নামে একাধিক পণ্য আছে:\n{_wq_opts}\n\n"
                            f"কোনটা চান? সাইজসহ পুরো নাম ও পরিমাণ লিখুন।\n"
                            f"যেমন: {_wq_close[0]['product_name']} ({_wq_qty})"
                        )
                        _wq_did_something = True
                        convo_log.set_path("intent:wishlist_update:ambiguous")
                        print(f"[REPLY] to={sender_psid} query={text!r} intent=wishlist_update:ambiguous reply={reply!r}", flush=True)
                        await send_text_message(sender_psid, reply, page_id, access_token)
                        return
                    elif len(_wq_close) == 1:
                        _wq_found = _wq_close[0]
                        _existing_in_cart = next(
                            (c for c in _wq_cart if c.get("id") == _wq_found.get("id")), None
                        )
                        if _existing_in_cart:
                            _existing_in_cart["qty"] = _wq_qty
                        else:
                            _wq_cart.append({
                                "id": _wq_found.get("id"),
                                "product_name": _wq_found.get("product_name"),
                                "price": _wq_found.get("price"),
                                "discount_price": _wq_found.get("discount_price"),
                                "qty": _wq_qty,
                                "post_link": _wq_found.get("post_link"),
                                "category": _wq_found.get("category"),
                            })
                        _wq_found_ok = True
                        _wq_did_something = True

                    if not _wq_found_ok:
                        _wq_did_something = True
                        _wq_help = (
                            "\n\n✏️ পরিমাণ বাড়াতে/কমাতে লিখুন: পণ্যের নাম (সংখ্যা)  যেমন: Juice - Mango (3)\n"
                            "🗑️ সরাতে লিখুন: পণ্যের নাম (0)  যেমন: Juice - Mango (0)"
                        )
                        reply = (
                            f"'{_wq_name}' পাওয়া যায়নি। সঠিক পণ্যের নাম (সাইজসহ) লিখে খুঁজুন, তারপর উইশলিস্টে যোগ করুন।"
                            + (_wq_help if _wq_cart else "")
                        )
                        convo_log.set_path("intent:wishlist_update:not_found")
                        print(f"[REPLY] to={sender_psid} query={text!r} intent=wishlist_update:not_found reply={reply!r}", flush=True)
                        await send_text_message(sender_psid, reply, page_id, access_token)
                        return

                if _wq_did_something:
                    _save_cart(db, session_row, _wq_cart)
                    _wq_help = (
                        "\n\n✏️ পরিমাণ বাড়াতে/কমাতে লিখুন: পণ্যের নাম (সংখ্যা)  যেমন: Juice - Mango (3)\n"
                        "🗑️ সরাতে লিখুন: পণ্যের নাম (0)  যেমন: Juice - Mango (0)"
                    )
                    if _wq_cart:
                        reply = (
                            f"✅ উইশলিস্ট আপডেট হয়েছে!\n\n"
                            f"🛒 উইশলিস্ট ({len(_wq_cart)} টি পণ্য):\n"
                            + _format_wishlist_summary(_wq_cart)
                            + _wq_help
                            + "\n\nআরও পণ্য খুঁজুন, বা 'Place Order' লিখে অর্ডার দিন।"
                        )
                    else:
                        reply = (
                            "✅ পণ্যটি উইশলিস্ট থেকে সরানো হয়েছে।\n\n"
                            "আরও পণ্য খুঁজুন, বা 'Place Order' লিখে অর্ডার দিন।"
                        )
                    convo_log.set_path("intent:wishlist_update")
                    print(f"[REPLY] to={sender_psid} query={text!r} intent=wishlist_update reply={reply!r}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return

            # ── Stage 0b: Pure-digit guard ───────────────────────���──────────────
            # A message that is nothing but digits is a phone number or a typo —
            # not a purchase signal. Prevent it from hitting order_intent and
            # silently adding the last-shown product to the wishlist.
            if re.match(r'^\s*\d+\s*$', text or ""):
                reply = (
                    "এই ১১-সংখ্যার নম্বরে কোনো অর্ডার পাইনি। 🙏\n"
                    "অর্ডার আইডি বা অর্ডারের সময় ব্যবহৃত ফোন নম্বর ঠিক আছে কি? "
                    "পণ্য খুঁজতে পণ্যের নাম লিখুন।"
                )
                convo_log.set_path("digits_only_guard")
                print(f"[REPLY] to={sender_psid} query={text!r} intent=digits_only_guard reply={reply!r}", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            # B1 — direct exact-name resolver. If the (possibly rewritten)
            # text is a single-line exact match for a live product on this
            # page, answer directly. Same shared code path the URL resolver
            # uses, so wishlist-first + last_search_results + session update
            # all behave identically. Skips LLM classification + cascade.
            _direct_needle = (text_for_search or "").strip()
            if _direct_needle and "\n" not in _direct_needle and 3 <= len(_direct_needle) <= 120:
                _direct_hit = product_repo.get_by_name_for_page(db, page.id, _direct_needle)
                if _direct_hit is not None and _direct_hit.review_status == "live":
                    await _reply_with_direct_product(
                        db, page, sender_psid, page_id, access_token,
                        _serialize_product(_direct_hit),
                        header="হ্যাঁ! আমরা এটি পেয়েছি ✅",
                        log_tag="direct_name",
                    )
                    return

            _recent_turns = list(session_row.recent_turns or []) if session_row else []
            intent_result = await intent.classify_intent(db, text_for_search, recent_turns=_recent_turns)

            # order_intent always demotes to product_search here — the
            # cart is only ever mutated by the explicit "Add Wishlist" phrase
            # (Section 9) or the `ProductName (N)` syntax (Section 13), both
            # of which are handled BEFORE intent classification. A message the
            # LLM reads as intent-to-buy ("i want to buy X") should show the
            # product card with hint text, not silently add to the cart.
            if intent_result["intent"] == "order_intent":
                _raw_query = intent_result.get("normalized_query") or text.strip("?! ").strip()
                intent_result = {"intent": "product_search", "normalized_query": _raw_query}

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

            elif intent_result["intent"] == "identity_probe":
                reply = intent_result.get("cached_reply") or "আমরা সবসময় আপনার সেবায় আছি! 😊 আজ কী খুঁজছেন বলুন, সাহায্য করি!"

            elif intent_result["intent"] == "business_info":
                reply = await _answer_business_info_query(page, text)

            elif intent_result["intent"] == "catalog_overview":
                catalog_summary = _get_catalog_summary(db, page.id)
                reply = f"{catalog_summary}\n\nকোনটা সম্পর্কে আরও জানতে চান?"

            elif intent_result["intent"] == "complaint":
                reply = (
                    intent_result.get("cached_reply")
                    or "দুঃখিত! 🙏 আপনার অসুবিধার জন্য আমরা সত্যিই দুঃখিত।\n"
                    "আমরা আরও ভালো সেবা দেওয়ার চেষ্টা করব। কোনো প্রশ্ন বা সমস্যা থাকলে বলুন — সাহায্য করতে পারলে খুশি হব। 😊"
                )

            elif intent_result["intent"] == "order_status_inquiry":
                # C1: no more session-based "recent order" shortcut. Every
                # status question funnels through the 11-digit lookup so the
                # customer explicitly identifies which order they mean.
                reply = (
                    "অর্ডার স্ট্যাটাস দেখতে আপনার ১১-সংখ্যার অর্ডার আইডি "
                    "অথবা অর্ডারের সময় ব্যবহৃত ফোন নম্বর পাঠান। 😊"
                )

            elif intent_result["intent"] == "show_previous":
                _sp_row = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
                _sp_results = _session_last_products(_sp_row)
                if not _sp_results:
                    reply = "আগে কোনো পণ্য দেখানো হয়নি। কী খুঁজছেন বলুন! 😊"
                elif len(_sp_results) == 1:
                    reply = _build_product_reply(_sp_results[0], "আগে দেখানো পণ্য 🔁")
                else:
                    names = "\n".join(
                        f"- {p['product_name']} ({_price_line(p)})" + (f"\n  🔗 {p['post_link']}" if p.get("post_link") else "")
                        for p in _sp_results
                    )
                    reply = f"আগে দেখানো পণ্যগুলো 🔁\n{names}"

            elif intent_result["intent"] == "unrecognized":
                catalog_summary = _get_catalog_summary(db, page.id)
                reply = f"আমি ঠিক বুঝতে পারলাম না। 😊\n\n{catalog_summary}\n\nকী খুঁজছেন বলুন!"

            elif intent_result["intent"] == "checkout_intent":
                # checkout_intent (e.g. "checkout korbo") → same as "Place Order".
                _pending = orders_repo.find_recent_by_psid(db, page.id, sender_psid)
                _pending_reminder = ""
                if _pending is not None and _pending.status == OrderStatus.AWAITING_ADMIN_REVIEW:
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
                _checkout_cart = _get_cart(session_row)

                if not _checkout_cart:
                    # Strict: no fallback to last_search_results (same rule as
                    # "Place Order" — every ordered item must be explicitly
                    # added to the wishlist first).
                    reply = EMPTY_CART_REPLY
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
                    summary_lines: list[str] = ["🛒 আপনার উইশলিস্ট"]
                    product_total = Decimal("0")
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

                # C4 — wishlist-first check. If the query fuzzy-matches an
                # item already in the customer's cart, tell them so instead of
                # running the full cascade. Reads Redis (C2 mirror) with a DB
                # fallback via the already-loaded session_row.
                _wl_from_cache = wishlist_cache.get(page.id, sender_psid)
                _wl_cart = _wl_from_cache if _wl_from_cache is not None else _get_cart(session_row)
                _wl_hit = _wishlist_fuzzy_match(_wl_cart, search_query)
                if _wl_hit is not None:
                    convo_log.set_path("intent:product_search:wishlist_hit")
                    _wl_qty = _wl_hit.get("qty", 1)
                    reply = (
                        f"এই পণ্যটি ইতিমধ্যে আপনার উইশলিস্টে আছে (×{_wl_qty})। 🛒\n\n"
                        f"'Place Order' লিখে অর্ডার দিন,\n"
                        f"পরিমাণ বদলাতে: {_wl_hit['product_name']} (নতুন_সংখ্যা)\n"
                        f"সরাতে: {_wl_hit['product_name']} (0)"
                    )
                    print(f"[REPLY] to={sender_psid} query={text!r} intent=product_search:wishlist_hit product={_wl_hit['product_name']!r}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return

                target_category = _detect_target_category(db, page.id, text)
                if target_category:
                    print(f"[CATEGORY ANCHOR] query={text!r} -> filter category={target_category!r}", flush=True)

                # Extract price constraints from the raw user message
                price_constraints = extract_price_constraints(text)
                min_price = price_constraints["min_price"]
                max_price = price_constraints["max_price"]
                has_budget = min_price is not None or max_price is not None

                if has_budget:
                    print(f"[PRICE FILTER] min={min_price} max={max_price} query={text!r}", flush=True)

                # Use pre-loaded search results if available (from Stage 1.5b), otherwise search
                if "search_results" in intent_result and intent_result["search_results"] and not has_budget:
                    result = {"results": intent_result["search_results"], "tier": "found"}
                else:
                    result = await search.search_products(
                        db, page.id, search_query,
                        category=target_category, limit=6,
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

                _WISHLIST_HINT = WISHLIST_HINT
                _CHOOSE_HINT = (
                    "\n\n💡 পণ্য যোগ করতে লিখুন: পণ্যের নাম (পরিমাণ)  যেমন: Fish - Rui (1.5kg/L) (2)\n"
                    "অর্ডার দিতে কপি করুন:\n"
                    "Place Order"
                )

                if result["tier"] == "choose":
                    _display, _used_top_selling = _sort_choose_results(db, page.id, result["results"], limit=5)
                    _has_more = len(result["results"]) > 5
                    names = "\n".join(
                        f"- {p['product_name']} ({_price_line(p)})" + (f"\n  🔗 {p['post_link']}" if p.get("post_link") else "")
                        for p in _display
                    )
                    _more_note = "\n\n📦 আমাদের পেজে এরকম আরও পণ্য পাওয়া যাবে।" if _has_more else ""
                    if _used_top_selling:
                        _header = "🔥 বেশি বিক্রি হচ্ছে এই ৫টি:"
                    elif has_budget:
                        bl = _budget_label()
                        _header = f"হ্যাঁ, {bl} আমাদের কাছে আছে! 😊 সাশ্রয়ী দামে:"
                    else:
                        _header = "হ্যাঁ, আমাদের কাছে আছে! 😊 সাশ্রয়ী দামে:"
                    if _used_top_selling or has_budget:
                        reply = f"{_header}\n{names}{_more_note}\n\nকোনটা চান?" + _CHOOSE_HINT
                    else:
                        reply = f"{_header}\n{names}{_more_note}\n\nকোনটা চান, বা আপনার বাজেট বলুন?" + _CHOOSE_HINT
                    intent.set_last_search_results(db, sender_psid, page.id, _display)

                elif result["tier"] == "found":
                    p = result["results"][0]
                    if has_budget:
                        bl = _budget_label()
                        header = f"{bl} পাওয়া গেছে ✅"
                    else:
                        header = "হ্যাঁ! আমরা এটি পেয়েছি ✅"
                    reply = _build_product_reply(p, header) + _WISHLIST_HINT
                    intent.set_last_search_results(db, sender_psid, page.id, result["results"])

                elif result["tier"] == "similar":
                    p = result["results"][0]
                    # Gap 6 — "similar" means close match found, not that the product is
                    # unavailable. Old template "এই মুহূর্তে ঠিক এটি নেই" was factually wrong
                    # when the product IS in stock (e.g. "পেঁয়াজ" → "Onion / Deshi Piyaj").
                    header = "এটা কি খুঁজছেন? 🔍"
                    reply = _build_product_reply(p, header) + _WISHLIST_HINT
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
                            reply = f"{bl} আমাদের কাছে এগুলো পাওয়া যাচ্ছে:\n{_cheap_lines}\n\nকোনটা চান?" + _WISHLIST_HINT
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
                                reply = f"দুঃখিত, {bl} কোনো পণ্য নেই। আমাদের সবচেয়ে সাশ্রয়ী পণ্য: {_p.product_name} — ৳{format_currency(_ep)}। বাজেট একটু বাড়ালে হয়তো হবে? 😊"
                            else:
                                reply = "এই মুহূর্তে কোনো পণ্য পাওয়া যাচ্ছে না। 😊"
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
                            reply = f"দুঃখিত, {bl} কোনো পণ্য পাওয়া যাচ্ছে না। তবে আমাদের কাছে আছে:\n{out_names}\n\nবাজেট একটু বাড়ালে হয়তো হবে? 😊"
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
