from datetime import datetime, timedelta

from app import models
from app.constants import SubscriptionState
from app.modules.bot.messages import msg
from app.modules.pages.services import llm_activation_service
import logging

logger = logging.getLogger(__name__)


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


def _grace_window_ended(db, page: models.Page) -> bool:
    """True when the page's grace window has fully elapsed. Decides which
    Bangla reply the customer gets; it never deletes anything (N9 — the
    hard delete belongs to the scheduled lifecycle sweep, which logs it,
    not to whichever customer message happens to arrive first)."""
    from app.core import global_config
    from app.modules.billing.services import page_account_service

    acc = page_account_service.get_for_page(db, page.id)
    if acc is None or acc.subscription_state != SubscriptionState.GRACE or not acc.grace_started_at:
        return False
    window = timedelta(days=global_config.grace_period_days(db))
    return (datetime.utcnow() - acc.grace_started_at) >= window


def _llm_gate_check(db, page: models.Page) -> tuple[bool, str]:
    """Return (ok, reason). Runs BEFORE any LLM/embedding call in the webhook.
    Reads a cached snapshot (Redis) of PageAccount so the hot path skips
    Postgres, and does the `active → grace` bookkeeping inline the first
    time expiry is detected — no scheduler dependence. Grace-window hard-
    delete is also inline: the first request to arrive after the window ends
    triggers the wipe."""
    if not page.is_meta_connected:
        # Token revoked/expired or the Page was disconnected — replying would
        # fail anyway; the owner sees the reason and a Reconnect button.
        return False, "meta_disconnected"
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
        if _grace_window_ended(db, page):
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
            from app.integrations import scheduler_state
            scheduler_state.mark_due_now(scheduler_state.SUBSCRIPTIONS)
        if page.llm_enabled:
            page.llm_enabled = False
        db.commit()
        subscription_cache.invalidate(page.id)
        return False, "subscription_grace"

    return True, "ok"
