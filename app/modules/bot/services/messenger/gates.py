import asyncio
import json
from datetime import datetime, timedelta

from app.integrations.openai_client import get_client
from app import models
from app.constants import SubscriptionState
from app.modules.bot.messages import msg
from app.modules.pages.services import llm_activation_service
from app.modules.pages.services.business_types import build_description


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
    return msg.get("gate.default")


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

    Fetches all business info fields (address, delivery, payment, hours),
    formats as JSON, and asks LLM to answer the user's question using only that data.
    If a field is empty/null, LLM is instructed to say 'not provided' rather than guess.
    """
    bp = page.business_profile
    if not bp:
        return msg.get("business_info.not_configured")

    business_info = {
        "business_address": bp.business_address,
        "delivery_charge_default": float(bp.delivery_charge_default) if bp.delivery_charge_default else None,
        "delivery_area_overrides": bp.delivery_area_overrides or [],
        "max_delivery_days": bp.max_delivery_days,
        "cod_enabled": bp.cod_enabled,
        "accepted_payment_methods": bp.accepted_payment_methods or [],
        "business_types": bp.business_types or [],
        "business_description": build_description(bp.business_types or [], "bn"),
    }

    system_prompt = msg.get("business_info_llm.system_prompt")

    user_message = f"""Business Information:
{json.dumps(business_info, indent=2, ensure_ascii=False)}

Customer Question: {user_question}"""

    try:
        client = get_client()

        # Sync OpenAI call offloaded to a thread so it never blocks the
        # event loop other concurrent ARQ jobs share.
        response = await asyncio.to_thread(
            client.chat.completions.create,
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
        return msg.get("business_info.llm_failed")
