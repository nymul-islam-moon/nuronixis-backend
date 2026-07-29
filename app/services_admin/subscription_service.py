"""Subscription lifecycle — queued → active → expired | cancelled.

Payment model: MANUAL CASH, recorded inline at subscription creation.
Clock model: subscription starts at next midnight and counts down only on days
when the page's LLM is enabled (pause mechanic — admin can toggle LLM off to
pause the day count).
"""
import os
import uuid
from datetime import datetime, timedelta
from typing import List, Optional
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import models
from app.repositories import subscription_repo, page_repo, plan_repo, business_profile_repo
from app.schemas_admin import SubscriptionCreate, SubscriptionDaysAdjust, SubscriptionPaymentUpdate


def _next_midnight() -> datetime:
    """Next local midnight (uses server TZ — set APP_TIMEZONE / TZ env var to Asia/Dhaka)."""
    now = datetime.now()
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


# ---- Read helpers ---------------------------------------------------------
def get_subscription(db: Session, sub_id: uuid.UUID) -> models.LLMSubscription:
    s = subscription_repo.get_by_id(db, sub_id)
    if not s:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subscription not found")
    return s


def list_subscriptions(db: Session, status_filter: Optional[str] = None,
                       page_id: Optional[uuid.UUID] = None,
                       offset: int = 0, limit: int = 100) -> List[models.LLMSubscription]:
    return subscription_repo.list_all(db, status=status_filter, page_id=page_id,
                                      offset=offset, limit=limit)


# ---- Create ---------------------------------------------------------------
def create_subscription(db: Session, page_id: uuid.UUID, data: SubscriptionCreate,
                        admin: models.Admin) -> models.LLMSubscription:
    """Create a queued subscription with inline payment. Starts at next midnight.
    Validates: page exists, plan active, payment >= plan price."""
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")

    plan = plan_repo.get_by_id(db, data.plan_id)
    if not plan:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")
    if not plan.is_active:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Plan '{plan.display_name}' is inactive.")
    if data.amount_paid_cents < plan.price_cents:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": "Payment is less than plan price.",
                "paid_cents": data.amount_paid_cents,
                "required_cents": plan.price_cents,
                "deficit_cents": plan.price_cents - data.amount_paid_cents,
            },
        )

    is_dev = os.getenv("APP_ENV") == "development"
    sub = models.LLMSubscription(
        page_id=page.id,
        plan_id=plan.id,
        remaining_days=plan.duration_days,
        starts_at=datetime.now() if is_dev else _next_midnight(),
        status="active" if is_dev else "queued",
        amount_paid_cents=data.amount_paid_cents,
        payment_method=data.payment_method,
        payment_ref=data.payment_ref,
        payment_note=data.payment_note,
    )
    sub = subscription_repo.create(db, sub)

    if is_dev:
        page.llm_enabled = True
        db.commit()
        db.refresh(page)

    return sub


# ---- Cancel (queued only) -------------------------------------------------
def cancel_subscription(db: Session, sub_id: uuid.UUID,
                        admin: models.Admin) -> models.LLMSubscription:
    """Cancel a queued subscription. Active/expired subs cannot be cancelled this way."""
    sub = get_subscription(db, sub_id)
    if sub.status != "queued":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Only queued subscriptions can be cancelled. Current status: '{sub.status}'.",
        )
    return subscription_repo.update(db, sub, {"status": "cancelled"})


# ---- Adjust days ----------------------------------------------------------
def adjust_days(db: Session, sub_id: uuid.UUID, data: SubscriptionDaysAdjust,
                admin: models.Admin) -> models.LLMSubscription:
    """Add or deduct days from an active or queued subscription.
    Expired and cancelled subscriptions cannot be adjusted."""
    sub = get_subscription(db, sub_id)
    if sub.status not in ("active", "queued"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Can only adjust active or queued subscriptions. Current status: '{sub.status}'.",
        )
    new_days = sub.remaining_days + data.adjustment_days
    if new_days < 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Adjustment would leave {new_days} remaining days. Result must be at least 1.",
        )
    return subscription_repo.update(db, sub, {"remaining_days": new_days})


# ---- Update payment -------------------------------------------------------
def update_payment(db: Session, sub_id: uuid.UUID, data: SubscriptionPaymentUpdate,
                   admin: models.Admin) -> models.LLMSubscription:
    """Correct payment method / ref / note after creation. Only provided fields change."""
    sub = get_subscription(db, sub_id)
    changes = data.model_dump(exclude_unset=True)
    if not changes:
        return sub
    return subscription_repo.update(db, sub, changes)


# ---- LLM toggle -----------------------------------------------------------
def _business_profile_complete(bp: models.BusinessProfile) -> tuple[bool, str]:
    if not bp or not bp.business_address or not bp.business_address.strip():
        return False, "business_address"
    has_payment = (bp.accepted_payment_methods and len(bp.accepted_payment_methods) > 0) or bp.cod_enabled
    if not has_payment:
        return False, "accepted_payment_methods or cod_enabled"
    return True, ""


def toggle_llm_on(db: Session, page_id: uuid.UUID,
                  admin: models.Admin) -> models.Page:
    """Turn LLM on for a page. Requires:
      1. Customer active  2. Page active  3. Meta connected
      4. Business profile complete  5. Active subscription with remaining days > 0"""
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")

    if page.llm_enabled:
        return page

    if not page.customer or not page.customer.is_active:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Customer is deactivated. Activate the customer first.")
    if not page.is_active:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Page is deactivated. Activate the page first.")
    if not page.is_meta_connected:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Meta is not connected. Register the page with valid Meta credentials first.")

    bp = business_profile_repo.get_by_page_id(db, page_id)
    ok, missing = _business_profile_complete(bp)
    if not ok:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Business profile incomplete — fill '{missing}' via PUT /page/business-info.")

    active_sub = subscription_repo.active_for_page(db, page_id)
    if not active_sub:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No active subscription found. Purchase a subscription via POST /admin/pages/{id}/subscriptions.",
        )

    page.llm_enabled = True
    db.commit()
    db.refresh(page)
    return page


def toggle_llm_off(db: Session, page_id: uuid.UUID,
                   admin: models.Admin) -> models.Page:
    """Turn LLM off. Always allowed — remaining_days will not be decremented while off."""
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")

    if not page.llm_enabled:
        return page

    page.llm_enabled = False
    db.commit()
    db.refresh(page)
    return page


# ---- Midnight sweep -------------------------------------------------------
def midnight_sweep(db: Session) -> dict:
    """Run once at each midnight:
    1. Decrement remaining_days for active subs whose page has llm_enabled=True.
       If remaining_days hits 0 → expire the sub; activate the next queued sub if any;
       otherwise turn LLM off.
    2. Activate any queued subs whose starts_at has arrived (sets llm_enabled=True).
    Returns counts for logging."""
    now = datetime.now()
    expired = 0
    activated = 0
    decremented = 0

    # Step 1: decrement active subscriptions (only where LLM is on — pause mechanic)
    active_subs = subscription_repo.list_active_with_llm_on(db)
    for sub in active_subs:
        sub.remaining_days -= 1
        decremented += 1
        if sub.remaining_days <= 0:
            sub.status = "expired"
            expired += 1
            # Try to activate the next queued sub for this page
            next_sub = subscription_repo.next_queued_for_page(db, sub.page_id)
            if next_sub:
                next_sub.status = "active"
                next_sub.starts_at = now
                activated += 1
                # LLM stays on — seamless handoff
            else:
                page = page_repo.get_by_id(db, sub.page_id)
                if page:
                    page.llm_enabled = False
    db.commit()

    # Step 2: activate queued subs whose starts_at has arrived
    # (pages that had no prior active sub — fresh starts)
    due = subscription_repo.list_queued_due(db, now)
    for sub in due:
        sub.status = "active"
        activated += 1
        page = page_repo.get_by_id(db, sub.page_id)
        if page:
            page.llm_enabled = True
    db.commit()

    return {"decremented": decremented, "expired": expired, "activated": activated}
