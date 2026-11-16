"""Notices about a Page's plan: ending soon, ended, messages almost or fully used up.

Raised from the nightly lifecycle sweep (no extra timer) to the super admin and the Page's manager, one line per
Page and problem. A renewal or top-up resolves them at once (`after_renewal`); the sweep also resolves whatever is
no longer true.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app import models
from app.constants import SubscriptionState
from app.modules.admin.services import notification_service

ENDING_SOON = timedelta(days=3)
LOW_SHARE = 0.10          # under 10 % of the granted messages left


def _keys(page_id) -> dict:
    return {"ending": f"sub-ending:{page_id}", "ended": f"sub-ended:{page_id}", "msgs": f"sub-msgs:{page_id}"}


def _say(db, page, key, *, kind, severity, label, body, details) -> None:
    name = page.page_name or page.page_username
    notification_service.to_page_watchers(db, page, kind=kind, category="subscription", severity=severity,
                                          label=label, title=f"{name} · {label}", body=body,
                                          dedupe_key=key, details=details)
    notification_service.raise_notice(db, notification_service.page_owner(page.id), kind=kind,
                                      category="subscription", severity=severity, label=label, title=label,
                                      body=body, link="/page/subscription", page=page, dedupe_key=key,
                                      details=details)


def _clear(db, page, key, outcome) -> None:
    notification_service.resolve_page_watchers(db, page, key, outcome)
    notification_service.resolve(db, notification_service.page_owner(page.id), key, outcome)


def tell_owner_plan(db: Session, page_id, *, plan: str | None = None, until: datetime | None = None,
                    messages_added: int | None = None) -> None:
    """A plan was assigned (plan / until) or messages topped up (messages_added): tell the Page owner."""
    owner = notification_service.page_owner(page_id)
    if messages_added:
        notification_service.raise_notice(
            db, owner, kind="messages_topped_up", category="subscription", severity="info",
            label="Messages added", title=f"{messages_added} messages added",
            body="Your message balance was topped up.", link="/page/subscription", page_id=page_id,
            details={"Added": messages_added})
    else:
        notification_service.raise_notice(
            db, owner, kind="plan_assigned", category="subscription", severity="info",
            label="Plan active", title=f"Plan active: {plan or 'your plan'}",
            body="Your plan is active and the bot answers your customers.", link="/page/subscription",
            page_id=page_id, details={"Plan": plan, "Until": until.strftime("%d %b %Y") if until else None})


def check(db: Session, acc: models.PageAccount, page: models.Page, now: datetime | None = None) -> None:
    """Raise what is true for this account right now and resolve what is not."""
    now = now or datetime.utcnow()
    k = _keys(page.id)
    state = acc.subscription_state
    if state == SubscriptionState.INACTIVE:
        return
    plan = acc.bundle_pack_name or acc.bundle_pack_code or "Plan"
    ends = acc.server_paid_until

    if state == SubscriptionState.GRACE:
        _clear(db, page, k["ending"], "The plan ended")
        _say(db, page, k["ended"], kind="subscription_ended", severity="critical", label="Plan ended",
             body="The plan has ended and the bot is silent. Assign a plan to bring it back; the Page's data is "
                  "deleted when the grace period is over.",
             details={"Plan": plan, "Ended on": ends.strftime("%d %b %Y") if ends else None})
        return
    _clear(db, page, k["ended"], "A plan is active again")

    if ends and now < ends <= now + ENDING_SOON:
        days = max(1, (ends - now).days + (1 if (ends - now).seconds else 0))
        _say(db, page, k["ending"], kind="subscription_ending", severity="warning", label="Plan ends soon",
             body=f"The plan ends in {days} day{'s' if days != 1 else ''}. Renew it to keep the bot answering.",
             details={"Plan": plan, "Ends on": ends.strftime("%d %b %Y"), "Messages left": acc.messages_remaining})
    elif ends and ends > now + ENDING_SOON:
        _clear(db, page, k["ending"], "The plan was renewed")

    granted = acc.messages_total_granted or 0
    left = acc.messages_remaining or 0
    if state == SubscriptionState.HALTED or (granted and left == 0):
        _say(db, page, k["msgs"], kind="subscription_messages_out", severity="critical", label="Messages used up",
             body="All messages of the plan are used, so the bot is silent. Top up messages to bring it back.",
             details={"Plan": plan, "Messages left": 0, "Messages granted": granted})
    elif granted and left < granted * LOW_SHARE:
        _say(db, page, k["msgs"], kind="subscription_messages_low", severity="warning", label="Messages almost used up",
             body=f"Only {left} of {granted} messages are left. Top up before they run out.",
             details={"Plan": plan, "Messages left": left, "Messages granted": granted})
    else:
        _clear(db, page, k["msgs"], "Messages were topped up")


def after_renewal(db: Session, page_id) -> None:
    """A plan was assigned or messages topped up: re-check this Page at once."""
    from app.modules.billing.repositories import page_account_repo          # noqa: PLC0415
    from app.modules.pages.services import page_service                     # noqa: PLC0415
    acc = page_account_repo.get_by_page_id(db, page_id)
    page = page_service.get_page(db, page_id)
    if acc is not None and page is not None:
        check(db, acc, page)
