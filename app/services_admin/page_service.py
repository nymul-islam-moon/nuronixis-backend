import uuid
from datetime import datetime, timedelta
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import auth, models, schemas
from app.meta_utils import fetch_meta_page, subscribe_page_to_webhook
from app.repositories import customer_repo, page_repo, subscription_repo, payment_repo


def register_page(db: Session, customer_id: uuid.UUID, data: schemas.PageCreate,
                  admin: models.Admin) -> dict:
    """Register a page with real Meta verification — refuses to create the row
    if the Graph API call fails. Also creates the BusinessProfile and subscribes
    the page to the `messages` webhook field."""
    customer = customer_repo.get_by_id(db, customer_id)
    if not customer:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")

    if page_repo.get_by_username(db, data.page_username):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Page username already exists",
        )

    page_info = fetch_meta_page(data.meta_page_access_token, data.meta_page_id)
    page_name = page_info.get("name")
    meta_page_id = data.meta_page_id or page_info.get("id")

    page = models.Page(
        customer_id=customer.id,
        page_name=page_name,
        page_username=data.page_username,
        page_password_hash=auth.hash_password(data.page_password),
        meta_app_id=data.meta_app_id,
        meta_app_secret=data.meta_app_secret,
        meta_page_id=meta_page_id,
        meta_page_access_token=data.meta_page_access_token,
        meta_webhook_verify_token=data.meta_webhook_verify_token,
        is_meta_connected=True,
        meta_connection_verified_at=datetime.utcnow(),
    )
    page = page_repo.create(db, page)

    business_profile = models.BusinessProfile(page_id=page.id)
    db.add(business_profile)
    db.commit()
    db.refresh(business_profile)

    webhook_subscribed, webhook_note = subscribe_page_to_webhook(meta_page_id, data.meta_page_access_token)

    return {
        "status": "success",
        "message": f"Page '{page_name}' registered successfully.",
        "page_id": page.id,
        "page_name": page_name,
        "meta_page_id": meta_page_id,
        "is_meta_connected": True,
        "webhook_subscribed": webhook_subscribed,
        "webhook_note": webhook_note,
    }


def set_page_active(db: Session, page_id: uuid.UUID, active: bool,
                    admin: models.Admin) -> models.Page:
    """Activation is a single-row flip. Deactivation also forces
    llm_enabled=False on the same page. Reactivating does NOT auto-enable the
    LLM — the admin must activate that separately."""
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")

    if bool(page.is_active) == active:
        return page

    if active and not page.customer.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot activate a page whose customer is deactivated. Activate the customer first.",
        )

    llm_cascaded = False
    if not active and page.llm_enabled:
        page.llm_enabled = False
        llm_cascaded = True

    page.is_active = active
    db.commit()
    db.refresh(page)

    return page


def _business_profile_complete(bp: models.BusinessProfile) -> tuple[bool, str]:
    """Return (ok, missing_field). Minimum required: address + at least one payment method or COD."""
    if not bp or not bp.business_address or not bp.business_address.strip():
        return False, "business_address"
    has_payment = (bp.accepted_payment_methods and len(bp.accepted_payment_methods) > 0) or bp.cod_enabled
    if not has_payment:
        return False, "accepted_payment_methods or cod_enabled"
    return True, ""


def set_llm_enabled(db: Session, page_id: uuid.UUID, enabled: bool,
                    admin: models.Admin) -> models.Page:
    """Gated LLM toggle.

    ACTIVATE — enforces full prereq chain, then handles two cases:
      • First activation / new cycle: starts the clock (expires_at = now + plan days)
      • Re-activation within window: bot back on, expires_at UNCHANGED
    DEACTIVATE — always allowed, expires_at UNCHANGED (clock keeps ticking).
    """
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")

    if bool(page.llm_enabled) == enabled:
        return page

    if enabled:
        # ── 1. Customer active ───────────────────────────────────────────────
        if not page.customer or not page.customer.is_active:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="Customer is deactivated. Activate the customer first.")

        # ── 2. Page active ───────────────────────────────────────────────────
        if not page.is_active:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="Page is deactivated. Activate the page first.")

        # ── 3. Meta connected ────────────────────────────────────────────────
        if not page.is_meta_connected:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="Meta is not connected. Register the page with valid Meta credentials first.")

        # ── 4. Business profile complete ─────────────────────────────────────
        bp = db.query(models.BusinessProfile).filter(
            models.BusinessProfile.page_id == page_id
        ).first()
        ok, missing = _business_profile_complete(bp)
        if not ok:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail=f"Business profile incomplete — fill '{missing}' via PUT /page/business-info.")

        # ── 5. Subscription check + clock logic ──────────────────────────────
        now = datetime.utcnow()
        clock_still_running = (
            page.llm_expires_at is not None and page.llm_expires_at > now
        )
        subscription_expired = (
            page.llm_expires_at is not None and page.llm_expires_at <= now
        )

        if subscription_expired:
            # Hard block — no force-activation after expiry, even by admin.
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "message": "Subscription expired. Cannot activate LLM.",
                    "expired_at": page.llm_expires_at.isoformat(),
                    "action": "Set up a new subscription via POST /admin/pages/{id}/subscription/setup then activate again.",
                },
            )

        if clock_still_running:
            # Re-activation: admin deactivated within the paid window.
            # Just turn the bot back on — expires_at stays exactly as-is.
            pass
        else:
            # First activation OR new cycle after expiry.
            # Need a 'ready' subscription (payment already recorded and verified).
            sub = (
                db.query(models.LLMSubscription)
                .filter(models.LLMSubscription.page_id == page_id,
                        models.LLMSubscription.status == "ready")
                .order_by(models.LLMSubscription.created_at.desc())
                .first()
            )
            if sub is None:
                # Check if there's an expired one to give a clearer message
                any_sub = (
                    db.query(models.LLMSubscription)
                    .filter(models.LLMSubscription.page_id == page_id)
                    .order_by(models.LLMSubscription.created_at.desc())
                    .first()
                )
                if any_sub and any_sub.status in ("active", "expired"):
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                        detail="Subscription has expired. Set up a new subscription via POST /admin/pages/{id}/subscription/setup.")
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                    detail="No paid subscription found. Call POST /admin/pages/{id}/subscription/setup first.")

            # Start the clock NOW — expires_at = activation moment + plan duration
            expires_at = now + timedelta(days=int(sub.plan_duration_days))
            page.llm_activated_at = now
            page.llm_expires_at = expires_at
            sub.activated_at = now
            sub.expires_at = expires_at
            sub.status = "active"
            db.flush()

    page.llm_enabled = enabled
    db.commit()
    db.refresh(page)

    return page


def delete_page(db: Session, page_id: uuid.UUID, admin: models.Admin) -> dict:
    """Delete a page and cascade its children (payments → subscriptions →
    business_profile → page). Ordered so each parent is gone before its child ref."""
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")

    sub_ids = subscription_repo.ids_for_pages(db, [page_id])
    payments_deleted = payment_repo.delete_by_subscriptions(db, sub_ids)
    subs_deleted = subscription_repo.delete_by_pages(db, [page_id])

    bp_deleted = (
        db.query(models.BusinessProfile)
        .filter(models.BusinessProfile.page_id == page_id)
        .delete(synchronize_session=False)
    )
    db.commit()

    page_name = page.page_name
    customer_id = str(page.customer_id)
    db.delete(page)
    db.commit()

    return {
        "status": "success",
        "message": f"Page '{page_name}' deleted",
        "cascade": {
            "subscriptions": subs_deleted,
            "payments": payments_deleted,
            "business_profile": bp_deleted,
        },
    }
