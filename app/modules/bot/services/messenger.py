from decimal import Decimal
from datetime import datetime, timedelta
import json
import os
import re
import uuid

import httpx
from sqlalchemy.exc import IntegrityError
from app.integrations.openai_client import get_client

from app.core.database import SessionLocal
from app import models
from app.shared import convo_log
from app.modules.catalog.services.search import cascade as search
from app.modules.bot.services import intent
from app.modules.customers.services import orders
from app.modules.pages.services import llm_activation_service
from app.modules.catalog.services.price_extractor import extract_price_constraints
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
    rows = (
        db.query(models.Product.category)
        .filter(models.Product.page_id == page_id)
        .distinct()
        .all()
    )
    matches = set()
    for (cat,) in rows:
        cat_low = (cat or "").lower()
        if any(v in cat_low for v in hit_group):
            matches.add(cat)
    if len(matches) == 1:
        return next(iter(matches))
    return None


def _llm_gate_check(db, page: models.Page) -> tuple[bool, str]:
    """Return (ok, reason). Runs BEFORE any LLM/embedding call in the webhook.
    LLM is active if admin has enabled it."""
    if not llm_activation_service.is_llm_active(db, page.id):
        return False, "llm_disabled"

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
        return body

    print(f"[SEND ERROR] to={recipient_psid} status={resp.status_code} body={resp.text}", flush=True)
    convo_log.record_outbound(message_text, kind="text", extra={"send_error": resp.text, "status": resp.status_code})
    return {"error": resp.text}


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
    return reply


def _get_active_draft_order(db, profile_id: uuid.UUID):
    """Return the most recent 'draft' Order for a CustomerProfile, or None. There
    should normally be at most one draft at a time — sorting by created_at desc
    is defensive against weird retry cases where two drafts co-exist."""
    return (
        db.query(models.Order)
        .filter(models.Order.customer_profile_id == profile_id, models.Order.status == "draft")
        .order_by(models.Order.created_at.desc())
        .first()
    )


def _load_business_settings(db, page_id: str) -> dict:
    """Read business settings from BusinessProfile for checkout form pre-fill."""
    page = db.query(models.Page).filter(models.Page.meta_page_id == page_id).first()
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
    """Build a catalog summary from the page owner's selected business types."""
    page = db.query(models.Page).filter(models.Page.id == page_id).first()
    if page and page.business_profile and page.business_profile.business_types:
        return build_description(page.business_profile.business_types, "bn")
    return "আমরা বিভিন্ন পণ্য বিক্রি করি!"


def _format_charge(value) -> str:
    """Render a Numeric charge field for display — falls back to a "—" so a
    fresh business with unset settings still gets a readable form."""
    if value is None:
        return "—"
    return format_currency(value)


def _session_last_products(session_row):
    return session_row.last_search_results if session_row and session_row.last_search_results else []


async def _check_direct_product_match(db, text: str, page_id, limit: int = 1):
    """Check if text directly matches a product name (without purchase language signals).
    Returns the product dict if match found, None otherwise.

    Used in order_intent handler to detect bare product names that would otherwise be
    misclassified by LLM when session memory has context."""
    import re

    normalized = text.strip().lower()
    # Check for purchase language signals
    has_purchase_signal = any(
        word in normalized for word in intent.PURCHASE_LANGUAGE
    ) or bool(re.search(intent.QUANTITY_PATTERN, normalized))

    if has_purchase_signal:
        # Has explicit purchase intent language — let order_intent handler use session memory
        print(f"[SEARCH] direct_match_skip: has_purchase_signal for {text!r}", flush=True)
        return None

    # No purchase signal — probe for direct product match via search cascade
    try:
        result = await search.search_products(db, page_id, text, limit=limit)
        print(f"[SEARCH] direct_match_probe: query={text!r} results={len(result.get('results', []))} tier={result.get('tier')}", flush=True)
        if result and result.get("results"):
            # Found a match — return the first result
            product = result["results"][0]
            print(f"[SEARCH] direct_product_match={product['product_name']!r} from message={text!r}", flush=True)
            return product
    except Exception as e:
        # Search failed or no match — return None, let order_intent use session memory
        print(f"[SEARCH] direct_match_error: {e}", flush=True)

    return None


async def _handle_checkout_flow(db, profile, session_row, active_draft, sender_psid, page_id,
                                 access_token, customer_id, text) -> bool:
    """Called ONLY when session.phase == "checkout" and an active draft Order
    exists (Parts 5 + 6). Returns True if the message was handled (reply sent),
    False if the caller should fall through to normal intent handling — e.g.
    the customer sent a completely unrelated greeting mid-checkout that isn't
    a form reply and isn't a cancel-signal either."""
    biz = _load_business_settings(db, page_id)
    normalized = text.strip().lower()

    # --- If a cancel prompt was just sent, this reply is the answer ---
    if session_row.awaiting_cancel_confirmation:
        if normalized in CANCEL_AFFIRMATIVE:
            active_draft.status = "cancelled"
            # Trust penalty — profile row is guaranteed to exist by Part 2, so this is a
            # plain decrement, no upsert. Numeric subtraction is via Decimal to keep type consistent.
            current = Decimal(str(profile.trust_score if profile.trust_score is not None else 0))
            profile.trust_score = current - Decimal("0.5")
            session_row.phase = "product_search"
            session_row.awaiting_cancel_confirmation = False
            db.commit()
            print(f"[TRUST] Checkout cancelled, penalty applied: psid={sender_psid} new_score={profile.trust_score}", flush=True)
            reply = "ঠিক আছে, অর্ডারটি বাতিল করা হলো। আপনি কী খুঁজছেন বলুন!"
            print(f"[REPLY] to={sender_psid} query={text!r} intent=checkout_cancelled reply={reply!r}", flush=True)
            await send_text_message(sender_psid, reply, page_id, access_token)
            return True
        if normalized in CANCEL_NEGATIVE:
            session_row.awaiting_cancel_confirmation = False
            db.commit()
            reply = (
                f"ঠিক আছে, অর্ডার তথ্য দিয়ে আপনার অর্ডারটি ({active_draft.product_name}) "
                "কনফার্ম করুন — Name, Phone, Address এবং Transaction ID একসাথে পাঠান।"
            )
            print(f"[REPLY] to={sender_psid} query={text!r} intent=checkout_cancel_declined reply={reply!r}", flush=True)
            await send_text_message(sender_psid, reply, page_id, access_token)
            return True
        # Ambiguous reply while awaiting cancel confirmation — re-ask.
        reply = f"'হ্যাঁ' লিখুন অর্ডারটি বাতিল করতে, অথবা 'না' লিখে অর্ডার তথ্য পাঠান কনফার্ম করতে।"
        print(f"[REPLY] to={sender_psid} query={text!r} intent=checkout_cancel_reask reply={reply!r}", flush=True)
        await send_text_message(sender_psid, reply, page_id, access_token)
        return True

    # --- Try parsing the message as an order form (Part 5) ---
    parsed = orders.try_parse_order_form(text)

    if parsed:
        effective_name = parsed.get("customer_name") or profile.name
        effective_phone = parsed.get("phone") or profile.phone
        effective_address = parsed.get("address") or profile.address
        # transaction_id has no profile fallback — must be freshly provided every order.
        effective_txn = parsed.get("transaction_id")

        if effective_name and effective_phone and effective_address and effective_txn:
            # Persist any newly provided profile fields — keep saved values otherwise.
            if parsed.get("customer_name"):
                profile.name = parsed["customer_name"]
            if parsed.get("phone"):
                profile.phone = parsed["phone"]
            if parsed.get("address"):
                profile.address = parsed["address"]

            zone = orders.determine_delivery_zone(biz.get("business_address"), effective_address)
            # Resolve delivery charge: check area overrides first, fall back to default
            charge = biz.get("delivery_charge_default")
            for override in (biz.get("delivery_area_overrides") or []):
                area = (override.get("area") or "").lower()
                if area and area in (effective_address or "").lower():
                    charge = override.get("charge", charge)
                    break

            active_draft.transaction_id = effective_txn
            active_draft.delivery_zone = zone
            active_draft.delivery_charge = charge
            active_draft.status = "pending"
            session_row.phase = "discovery"
            session_row.awaiting_cancel_confirmation = False
            db.commit()

            max_days = biz.get("max_delivery_days")
            days_str = str(max_days) if max_days is not None else "কয়েক"
            reply = (
                "ধন্যবাদ! 🙏 আপনার অর্ডার তথ্য পেয়েছি।\n"
                f"আনুমানিক {days_str} দিনের মধ্যে ডেলিভারি হবে।\n"
                "১২ ঘণ্টার মধ্যে পেমেন্ট যাচাই করে নিশ্চিত করা হবে। ধন্যবাদ! 😊"
            )
            print(f"[CHECKOUT] Order submitted: order_id={active_draft.id} status=pending zone={zone}", flush=True)
            print(f"[REPLY] to={sender_psid} query={text!r} intent=checkout_submitted reply={reply!r}", flush=True)
            await send_text_message(sender_psid, reply, page_id, access_token)
            return True

        # Partial form — list what's still missing so the customer knows what to add.
        missing = []
        if not effective_name:
            missing.append("Name")
        if not effective_phone:
            missing.append("Phone")
        if not effective_address:
            missing.append("Address")
        if not effective_txn:
            missing.append("Transaction ID")
        reply = f"দয়া করে বাকি তথ্যগুলো দিন: {', '.join(missing)}"
        print(f"[CHECKOUT] Incomplete: missing {missing}", flush=True)
        print(f"[REPLY] to={sender_psid} query={text!r} intent=checkout_incomplete reply={reply!r}", flush=True)
        await send_text_message(sender_psid, reply, page_id, access_token)
        return True

    # --- Not form-shaped: Part 6 (checkout-lock). Classify as fallback. ---
    # Explicit cancel keyword shortcut avoids a needless LLM call for the obvious case.
    is_cancel_keyword = any(kw in normalized for kw in CANCEL_EXPLICIT_KEYWORDS)

    fallback_intent = None
    if not is_cancel_keyword:
        try:
            classification = await intent.classify_intent(db, text)
            fallback_intent = classification.get("intent")
        except Exception as e:
            print(f"[CHECKOUT] fallback classify failed: {e}", flush=True)

    if is_cancel_keyword or fallback_intent in ("product_search", "order_intent"):
        session_row.awaiting_cancel_confirmation = True
        db.commit()
        reply = (
            f"আপনার আগের অর্ডার ({active_draft.product_name}) এখনো কনফার্ম হয়নি। "
            "এটা বাতিল করতে চান? 'হ্যাঁ' লিখুন, অথবা অর্ডার তথ্য দিন কনফার্ম করতে।"
        )
        print(f"[CHECKOUT] Cancel prompt sent: psid={sender_psid} fallback_intent={fallback_intent}", flush=True)
        print(f"[REPLY] to={sender_psid} query={text!r} intent=checkout_cancel_prompt reply={reply!r}", flush=True)
        await send_text_message(sender_psid, reply, page_id, access_token)
        return True

    # Neither form data nor a switch/cancel signal — fall through so the caller
    # can handle greetings/business_info/etc. normally without breaking the checkout.
    return False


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
    try:
        page = db.query(models.Page).filter(models.Page.meta_page_id == page_id).first()
        if not page:
            print(f"[WEBHOOK] Unregistered page_id={page_id} — message dropped", flush=True)
            return
        access_token = page.meta_page_access_token

        convo_log.start_event(
            customer_id=None,
            page_id=page_id,
            psid=sender_psid,
            inbound_text=message.get("text"),
            mid=message.get("mid"),
        )

        # LLM pre-flight gate: check if LLM is enabled for this page.
        # If not, send a single canned Bangla apology and stop.
        gate_ok, gate_reason = _llm_gate_check(db, page)
        if not gate_ok:
            print(f"[GATE BLOCKED] page={page_id} psid={sender_psid} reason={gate_reason}", flush=True)
            convo_log.set_path(f"gated:{gate_reason}")
            await send_text_message(sender_psid, GATED_REPLY_BN, page_id, access_token)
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

        # Eager profile create + bot-enabled gate — Block B Part 2. Runs BEFORE
        # any other logic (attachment, test-bot commands, follow-up, intent
        # classification) so a muted psid never triggers a Send API call or an
        # LLM call. A new profile starts with bot_enabled=True, trust_score=0,
        # name/phone/address NULL — populated later by the checkout form flow.
        profile = (
            db.query(models.CustomerProfile)
            .filter(
                models.CustomerProfile.page_id == page.id,
                models.CustomerProfile.psid == sender_psid,
            )
            .first()
        )
        if profile is None:
            try:
                profile = models.CustomerProfile(
                    page_id=page.id,
                    psid=sender_psid,
                )
                db.add(profile)
                db.commit()
                db.refresh(profile)
                print(f"[PROFILE] New customer profile created: psid={sender_psid} page={page.id}", flush=True)
            except IntegrityError:
                # A near-simultaneous first message from the same psid can race the
                # UNIQUE(page_id, psid) constraint. Refetch and continue.
                db.rollback()
                profile = (
                    db.query(models.CustomerProfile)
                    .filter(
                        models.CustomerProfile.page_id == page.id,
                        models.CustomerProfile.psid == sender_psid,
                    )
                    .first()
                )

        if profile is not None and profile.bot_enabled is False:
            print(f"[TRUST] Bot disabled for psid={sender_psid} — message dropped, no reply sent", flush=True)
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

        # CASE B — text (product search, checkout, follow-ups, business info)
        if message.get("text"):
            text = message["text"]
            # --- Checkout-lock guard (Block B Parts 5+6) ---
            # If the customer is mid-checkout with a draft order, form parsing
            # and cancel handling take priority over every intent branch below.
            session_row = (
                db.query(models.ConversationSession)
                .filter(
                    models.ConversationSession.psid == sender_psid,
                    models.ConversationSession.page_id == page.id,
                )
                .first()
            )
            if session_row and session_row.phase == "checkout":
                active_draft = _get_active_draft_order(db, profile.id)
                if active_draft:
                    convo_log.set_path("checkout_flow")
                    handled = await _handle_checkout_flow(
                        db, profile, session_row, active_draft, sender_psid,
                        page_id, access_token, customer_id, text,
                    )
                    if handled:
                        return

            # Checked FIRST, before any intent classification — session-specific context
            # (what was just shown to THIS customer), not a general language pattern.
            followup_result = await intent.try_resolve_followup(db, sender_psid, page.id, text)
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
                _session_row_check = (
                    db.query(models.ConversationSession)
                    .filter_by(psid=sender_psid, page_id=page.id)
                    .first()
                )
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

                    bl = _bl()
                    if _budget_result["tier"] in ("found", "choose", "similar"):
                        if _budget_result["tier"] == "choose":
                            names = "\n".join(
                                f"- {p['product_name']} ({_price_line(p)})" for p in _budget_result["results"]
                            )
                            reply = f"হ্যাঁ, {bl} আমাদের কাছে আছে! 😊\n{names}\n\nকোনটা নেবেন?"
                            intent.set_last_search_results(db, sender_psid, page.id, _budget_result["results"])
                        else:
                            p = _budget_result["results"][0]
                            reply = _build_product_reply(p, f"{bl} পাওয়া গেছে ✅", lang)
                            intent.set_last_search_results(db, sender_psid, page.id, _budget_result["results"])
                    else:
                        reply = f"দুঃখিত, {bl} এই মুহূর্তে কোনো পণ্য পাওয়া যাচ্ছে না। বাজেট একটু বাড়ালে আরও অপশন দেখাতে পারব! 😊"

                    print(f"[REPLY] to={sender_psid} query={text!r} intent=budget_followup reply={reply!r}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return

            intent_result = await intent.classify_intent(db, text)
            convo_log.set_path(f"intent:{intent_result['intent']}")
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
                    reply = f"{opener} {catalog_summary}\n\nআজ কী খুঁজছেন?"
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

            elif intent_result["intent"] == "order_intent":
                # Resolve which product from session memory. session_row was set above the
                # checkout-lock guard only when it existed — reload defensively.
                session_row_now = (
                    db.query(models.ConversationSession)
                    .filter(
                        models.ConversationSession.psid == sender_psid,
                        models.ConversationSession.page_id == page.id,
                    )
                    .first()
                )
                quantity = intent_result.get("quantity", 1)

                # ---- PRODUCT MATCH FIX (Bug 2) ----
                # Before using session memory, check if the message itself is a bare product name
                print(f"[ORDER_INTENT] Checking direct match for: {text!r} page={page.id}", flush=True)
                direct_match = await _check_direct_product_match(db, text, page.id)
                print(f"[ORDER_INTENT] Direct match result: {direct_match is not None}", flush=True)
                chosen = None

                if direct_match:
                    # Message directly matches a product (no purchase language) — use it instead of session memory
                    chosen = direct_match
                    print(f"[SEARCH] direct_product_match found: {chosen['product_name']!r}", flush=True)
                else:
                    # No direct match — fall back to session memory as usual
                    last_products = _session_last_products(session_row_now)
                    if not last_products:
                        reply = "কোন পণ্যটি cart-এ যোগ করতে চান, তার নাম বলুন।"
                        print(f"[REPLY] to={sender_psid} query={text!r} intent=order_intent reply={reply!r}", flush=True)
                        await send_text_message(sender_psid, reply, page_id, access_token)
                        return
                    if len(last_products) > 1:
                        # Ambiguous — ask which one instead of guessing.
                        names = "\n".join(
                            f"- {p['product_name']} ({_price_line(p)})" for p in last_products
                        )
                        reply = _t(
                            lang,
                            f"কোনটি cart-এ যোগ করতে চান?\n{names}",
                            f"Which one would you like to add to cart?\n{names}",
                        )
                        print(f"[REPLY] to={sender_psid} query={text!r} intent=order_intent reply={reply!r}", flush=True)
                        await send_text_message(sender_psid, reply, page_id, access_token)
                        return

                    chosen = last_products[0]


                price_snapshot = chosen.get("discount_price") if chosen.get("discount_price") is not None else chosen.get("price")

                cart = (
                    db.query(models.Cart)
                    .filter(models.Cart.customer_profile_id == profile.id)
                    .first()
                )

                if cart is None:
                    cart = models.Cart(
                        customer_profile_id=profile.id,
                        last_item_added_at=datetime.utcnow()
                    )
                    db.add(cart)
                    db.commit()
                    db.refresh(cart)
                else:
                    cart.last_item_added_at = datetime.utcnow()
                    db.commit()

                cart_item = models.CartItem(
                    cart_id=cart.id,
                    product_id=chosen.get("id"),
                    product_name=chosen.get("product_name") or "",
                    price=Decimal(str(price_snapshot)) if price_snapshot is not None else Decimal("0"),
                    quantity=quantity,
                )
                db.add(cart_item)
                db.commit()

                all_items = db.query(models.CartItem).filter(models.CartItem.cart_id == cart.id).all()
                item_lines = "\n".join(
                    f"- {i.product_name} x{i.quantity} (৳{format_currency(i.price)} each)" for i in all_items
                )
                total = sum(Decimal(str(i.price)) * i.quantity for i in all_items)

                reply = (
                    f"✅ Cart-এ যোগ হয়েছে: {chosen.get('product_name')} x{quantity}\n\n"
                    f"আপনার বর্তমান Cart:\n{item_lines}\n\n"
                    f"মোট: ৳{format_currency(total)}\n\n"
                    f"আরো কিছু নিবেন, নাকি checkout করবেন?"
                )

                print(f"[CART] Added item: cart_id={cart.id} product={chosen.get('product_name')!r} qty={quantity} psid={sender_psid}", flush=True)
                print(f"[REPLY] to={sender_psid} query={text!r} intent=order_intent reply={reply!r}", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            elif intent_result["intent"] == "cart_modify":
                from app.modules.customers.services.orders import resolve_cart_item

                # Get the active cart (reuse same expired-check logic as GET /api/cart)
                cart = db.query(models.Cart).filter(models.Cart.customer_profile_id == profile.id).first()

                if cart is None or not cart.last_item_added_at:
                    reply = "আপনার cart এখন খালি। কিছু খুঁজে যোগ করুন!"
                else:
                    # Check if cart is expired (>12 hours)
                    if datetime.utcnow() - cart.last_item_added_at.replace(tzinfo=None) > timedelta(hours=12):
                        db.delete(cart)
                        db.commit()
                        reply = "আপনার cart এখন খালি। কিছু খুঁজে যোগ করুন!"
                    else:
                        # Try to match the product_reference against cart items
                        matched_item = resolve_cart_item(db, cart.id, intent_result.get("product_reference", ""))

                        if matched_item is None:
                            # List current items for clarification
                            all_items = db.query(models.CartItem).filter(models.CartItem.cart_id == cart.id).all()
                            if not all_items:
                                reply = "আপনার cart এখন খালি। কিছু খুঁজে যোগ করুন!"
                            else:
                                item_names = "\n".join(f"- {i.product_name}" for i in all_items)
                                reply = (
                                    f"বুঝতে পারিনি কোন পণ্যটি বলছেন। আপনার cart-এ আছে:\n{item_names}\n\n"
                                    f"কোনটা বলছেন?"
                                )
                        elif intent_result.get("action") == "remove":
                            db.delete(matched_item)

                            # Check if cart is now empty
                            remaining = db.query(models.CartItem).filter(models.CartItem.cart_id == cart.id).all()

                            if not remaining:
                                # Remove the cart too
                                db.delete(cart)
                                db.commit()
                                reply = f"✅ {matched_item.product_name} cart থেকে সরানো হয়েছে। আপনার cart এখন খালি।"
                            else:
                                # Update last_item_added_at
                                cart.last_item_added_at = datetime.utcnow()
                                db.commit()

                                item_lines = "\n".join(
                                    f"- {i.product_name} x{i.quantity} (৳{format_currency(i.price)} each)" for i in remaining
                                )
                                total = sum(Decimal(str(i.price)) * i.quantity for i in remaining)
                                reply = (
                                    f"✅ {matched_item.product_name} cart থেকে সরানো হয়েছে।\n\n"
                                    f"বর্তমান Cart:\n{item_lines}\n\n"
                                    f"মোট: ৳{format_currency(total)}\n\n"
                                    f"আরো পরিবর্তন করবেন, নাকি checkout করবেন?"
                                )
                            print(f"[CART] Removed item: cart_id={cart.id} product={matched_item.product_name!r} psid={sender_psid}", flush=True)
                        elif intent_result.get("action") == "change_quantity":
                            new_qty = intent_result.get("new_quantity")
                            if not new_qty or new_qty < 1:
                                reply = "নতুন quantity বুঝতে পারিনি। কত পিস/কেজি চান বলুন।"
                            else:
                                old_qty = matched_item.quantity
                                matched_item.quantity = new_qty
                                cart.last_item_added_at = datetime.utcnow()
                                db.commit()

                                all_items = db.query(models.CartItem).filter(models.CartItem.cart_id == cart.id).all()
                                item_lines = "\n".join(
                                    f"- {i.product_name} x{i.quantity} (৳{format_currency(i.price)} each)" for i in all_items
                                )
                                total = sum(Decimal(str(i.price)) * i.quantity for i in all_items)
                                reply = (
                                    f"✅ {matched_item.product_name} এখন x{new_qty}।\n\n"
                                    f"বর্তমান Cart:\n{item_lines}\n\n"
                                    f"মোট: ৳{format_currency(total)}\n\n"
                                    f"আরো পরিবর্তন করবেন, নাকি checkout করবেন?"
                                )
                                print(f"[CART] Quantity changed: cart_id={cart.id} product={matched_item.product_name!r} old_qty={old_qty} new_qty={new_qty} psid={sender_psid}", flush=True)
                        else:
                            reply = "কী করতে চান তা বুঝতে পারিনি।"

                print(f"[REPLY] to={sender_psid} query={text!r} intent=cart_modify reply={reply!r}", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            elif intent_result["intent"] == "checkout_intent":
                # Get active cart
                cart = db.query(models.Cart).filter(models.Cart.customer_profile_id == profile.id).first()

                if cart is None or not cart.last_item_added_at:
                    reply = "আপনার cart খালি, আগে কিছু যোগ করুন।"
                elif datetime.utcnow() - cart.last_item_added_at.replace(tzinfo=None) > timedelta(hours=12):
                    db.delete(cart)
                    db.commit()
                    reply = "আপনার cart খালি, আগে কিছু যোগ করুন।"
                else:
                    # Check for existing pending order
                    pending = db.query(models.Order).filter(
                        models.Order.customer_profile_id == profile.id,
                        models.Order.status.in_(["draft", "pending"])
                    ).first()

                    if pending:
                        reply = "আপনার আগের অর্ডার এখনো confirm হয়নি, দয়া করে অপেক্ষা করুন।"
                    else:
                        # Show cart and ask confirm
                        all_items = db.query(models.CartItem).filter(models.CartItem.cart_id == cart.id).all()
                        item_lines = "\n".join(f"- {i.product_name} x{i.quantity} (৳{format_currency(i.price)} each)" for i in all_items)
                        total = sum(Decimal(str(i.price)) * i.quantity for i in all_items)

                        reply = (
                            f"আপনার Cart:\n{item_lines}\n\n"
                            f"মোট: ৳{format_currency(total)}\n\n"
                            f"এই cart ১২ ঘণ্টা পর্যন্ত সংরক্ষিত থাকবে।\n\n"
                            f"Confirm করবেন, নাকি বাতিল করবেন?"
                        )

                        # Set session to await confirmation
                        session_row = db.query(models.ConversationSession).filter_by(
                            psid=sender_psid, page_id=page.id
                        ).first()
                        if session_row:
                            session_row.phase = "checkout_confirm"
                            db.commit()

                print(f"[REPLY] to={sender_psid} query={text!r} intent=checkout_intent reply={reply!r}", flush=True)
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
                if has_budget:
                    print(f"[PRICE FILTER] min={min_price} max={max_price} query={text!r}", flush=True)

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

                if result["tier"] == "choose":
                    names = "\n".join(
                        f"- {p['product_name']} ({_price_line(p)})" for p in result["results"]
                    )
                    if has_budget:
                        bl = _budget_label()
                        reply = _t(
                            lang,
                            f"হ্যাঁ, {bl} আমাদের কাছে আছে! 😊\n{names}\n\nকোনটা নেবেন?",
                            f"Yes! Here's what we have {bl}:\n{names}\n\nWhich one would you like?",
                        )
                    else:
                        reply = _t(
                            lang,
                            f"হ্যাঁ, আমাদের কাছে আছে! 😊 এই মুহূর্তে পাওয়া যাচ্ছে:\n{names}\n\nকোনটা চান, বা আপনার বাজেট বলুন?",
                            f"Yes, we have it! 😊 Here's what's available:\n{names}\n\nWhich one would you like, or tell us your budget?",
                        )
                    intent.set_last_search_results(db, sender_psid, page.id, result["results"])

                elif result["tier"] == "found":
                    p = result["results"][0]
                    if has_budget:
                        bl = _budget_label()
                        header = _t(lang, f"{bl} পাওয়া গেছে ✅", f"Found within {bl} ✅")
                    else:
                        header = _t(lang, "হ্যাঁ! আমরা এটি পেয়েছি ✅", "Yes! We have this ✅")
                    reply = _build_product_reply(p, header, lang)
                    intent.set_last_search_results(db, sender_psid, page.id, result["results"])

                elif result["tier"] == "similar":
                    p = result["results"][0]
                    header = _t(
                        lang,
                        "এই মুহূর্তে ঠিক এটি নেই, তবে এটা আপনার পছন্দ হতে পারে:",
                        "We don't have that exact item, but you might like this:",
                    )
                    reply = _build_product_reply(p, header, lang)
                    intent.set_last_search_results(db, sender_psid, page.id, result["results"])

                else:  # tier == "none"
                    # When a budget filter was active and returned nothing, check if the
                    # product EXISTS outside the budget — then we can say "we have it but
                    # not within your budget" instead of a generic "not found".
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
                            category_items = (
                                db.query(models.Product)
                                .filter(
                                    models.Product.page_id == page.id,
                                    models.Product.category == target_category,
                                )
                                .order_by(models.Product.stock.desc(), models.Product.id)
                                .limit(6)
                                .all()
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
                                f"এই মুহূর্তে ঠিক এই পণ্যটি আমাদের কাছে নেই, তবে দুঃখিত হবেন না! 😊\n\n"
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
    finally:
        db.close()
