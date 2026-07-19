"""Subscription lifecycle service — pending -> active -> expired/cancelled/suspended.

Billing model: MANUAL CASH. Activation requires that the sum of Payments recorded
against the subscription's current cycle be >= plan.price_cents.
"""
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import List, Optional, Tuple
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import models
from app.repositories import (
    subscription_repo,
    payment_repo,
    plan_repo,
    page_repo,
)
from app.schemas_admin import PaymentCreate
from app.services_admin import audit_service


# ---- Read helpers ---------------------------------------------------------
def get_subscription(db: Session, sub_id: int) -> models.LLMSubscription:
    s = subscription_repo.get_by_id(db, sub_id)
    if not s:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subscription not found")
    return s


def list_subscriptions(db: Session, status_filter: Optional[str] = None,
                       page_id: Optional[int] = None, offset: int = 0, limit: int = 100
                       ) -> List[models.LLMSubscription]:
    return subscription_repo.list_all(db, status=status_filter, page_id=page_id,
                                      offset=offset, limit=limit)


def is_llm_active(page: models.Page) -> bool:
    """Cheap boolean check other services can call without hitting the subscription table."""
    return bool(
        page and page.llm_enabled
        and page.llm_expires_at is not None
        and page.llm_expires_at > datetime.utcnow()
    )


# ---- Cycle-start / paid calculation ---------------------------------------
def _cycle_start(sub: models.LLMSubscription) -> Optional[datetime]:
    """The start of the payment window we credit toward the CURRENT activation.
    None means "all-time" (first activation)."""
    # For simplicity: if the subscription has ever been activated, we count only
    # payments received since that activation (renewal cycle). If never activated,
    # count all-time payments (initial activation).
    return sub.activated_at


def _paid_cents(db: Session, sub: models.LLMSubscription) -> int:
    return payment_repo.sum_by_subscription_since(db, sub.id, _cycle_start(sub))


# ---- Create ---------------------------------------------------------------
def create_pending(db: Session, page_id: int, plan_id: int,
                   admin: models.Admin,
                   requested_by_customer_id: Optional[uuid.UUID] = None,
                   notes: Optional[str] = None) -> models.LLMSubscription:
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    plan = plan_repo.get_by_id(db, plan_id)
    if not plan:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")

    sub = models.LLMSubscription(
        page_id=page.id,
        plan_id=plan.id,
        # Denormalized snapshot — kept for history if the Plan row later changes.
        plan_name=plan.code,
        plan_duration_days=plan.duration_days,
        plan_price=Decimal(plan.price_cents) / Decimal(100),
        currency=plan.currency,
        status="pending_approval",
        requested_by_customer_id=requested_by_customer_id,
        approval_notes=notes,
        monthly_message_limit=plan.monthly_message_limit or 0,
        monthly_product_upload_limit=plan.monthly_upload_limit or 0,
        max_concurrent_conversations=plan.max_concurrent_conversations or 100,
    )
    sub = subscription_repo.create(db, sub)

    audit_service.record(
        db, admin.id, "create_subscription", "subscription", str(sub.id),
        {"page_id": page.id, "plan_id": plan.id, "plan_code": plan.code},
    )
    return sub


# ---- Payments -------------------------------------------------------------
def record_payment(db: Session, subscription_id: int, data: PaymentCreate,
                   admin: models.Admin) -> models.Payment:
    sub = get_subscription(db, subscription_id)
    payment = models.Payment(
        subscription_id=sub.id,
        amount_cents=data.amount_cents,
        currency=data.currency,
        method=data.method,
        receipt_ref=data.receipt_ref,
        note=data.note,
        received_at=data.received_at or datetime.utcnow(),
        recorded_by_admin_id=admin.id,
    )
    payment = payment_repo.create(db, payment)

    audit_service.record(
        db, admin.id, "record_payment", "subscription", str(sub.id),
        {
            "payment_id": payment.id,
            "amount_cents": data.amount_cents,
            "method": data.method,
        },
    )
    return payment


# ---- Activate -------------------------------------------------------------
_ACTIVATE_ALLOWED_FROM = {"pending_approval", "expired", "suspended"}


def _required_cents(sub: models.LLMSubscription) -> int:
    if sub.plan is not None:
        return int(sub.plan.price_cents)
    # Fallback for legacy rows: plan_price is in currency units.
    return int(Decimal(sub.plan_price or 0) * Decimal(100))


def activate(db: Session, subscription_id: int, admin: models.Admin,
             notes: Optional[str] = None) -> models.LLMSubscription:
    """Activate a subscription IFF sufficient cash payments have been recorded.

    NOTE ON SCHEMA: llm_subscriptions gained a new `plan_id` column. Because
    Base.metadata.create_all() only creates *missing* tables, dev environments
    that already have llm_subscriptions must DROP TABLE llm_subscriptions CASCADE
    once (per CLAUDE.md) for the column to appear.
    """
    sub = get_subscription(db, subscription_id)
    if sub.status not in _ACTIVATE_ALLOWED_FROM:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot activate a subscription in status '{sub.status}'.",
        )

    paid = _paid_cents(db, sub)
    required = _required_cents(sub)
    if paid < required:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": "Insufficient payments recorded for activation.",
                "paid_cents": paid,
                "required_cents": required,
                "deficit_cents": required - paid,
            },
        )

    now = datetime.utcnow()
    duration = sub.plan.duration_days if sub.plan else sub.plan_duration_days
    expires_at = now + timedelta(days=int(duration))

    changes = {
        "status": "active",
        "activated_at": now,
        "expires_at": expires_at,
        "approved_by_admin_id": admin.id,
        "approval_notes": notes,
        "approval_timestamp": now,
    }
    sub = subscription_repo.update(db, sub, changes)

    # Mirror onto Page for the cheap runtime check other services use.
    page = page_repo.get_by_id(db, sub.page_id)
    if page:
        page.llm_enabled = True
        page.llm_activated_at = now
        page.llm_expires_at = expires_at
        db.commit()
        db.refresh(page)

    audit_service.record(
        db, admin.id, "activate_subscription", "subscription", str(sub.id),
        {"paid_cents": paid, "required_cents": required, "expires_at": expires_at.isoformat()},
    )
    return sub


# ---- Cancel / Suspend -----------------------------------------------------
def cancel(db: Session, subscription_id: int, admin: models.Admin,
           reason: Optional[str] = None) -> models.LLMSubscription:
    sub = get_subscription(db, subscription_id)
    now = datetime.utcnow()
    sub = subscription_repo.update(db, sub, {
        "status": "cancelled",
        "cancelled_at": now,
        "approval_notes": reason or sub.approval_notes,
    })

    page = page_repo.get_by_id(db, sub.page_id)
    if page:
        page.llm_enabled = False
        db.commit()

    audit_service.record(
        db, admin.id, "cancel_subscription", "subscription", str(sub.id),
        {"reason": reason},
    )
    return sub


def suspend(db: Session, subscription_id: int, admin: models.Admin,
            reason: Optional[str] = None) -> models.LLMSubscription:
    sub = get_subscription(db, subscription_id)
    sub = subscription_repo.update(db, sub, {
        "status": "suspended",
        "approval_notes": reason or sub.approval_notes,
    })

    page = page_repo.get_by_id(db, sub.page_id)
    if page:
        page.llm_enabled = False
        db.commit()

    audit_service.record(
        db, admin.id, "suspend_subscription", "subscription", str(sub.id),
        {"reason": reason},
    )
    return sub


# ---- Expiration sweep -----------------------------------------------------
def expire_due(db: Session) -> int:
    """Flip active subscriptions whose expires_at has passed to 'expired' and
    disable LLM on their pages. Returns the number of subscriptions expired."""
    due = subscription_repo.list_due_expiration(db)
    n = 0
    for sub in due:
        subscription_repo.update(db, sub, {"status": "expired"})
        page = page_repo.get_by_id(db, sub.page_id)
        if page:
            page.llm_enabled = False
            db.commit()
        n += 1
    if n:
        print(f"[SUBS EXPIRE] Expired {n} subscription(s).", flush=True)
    return n
