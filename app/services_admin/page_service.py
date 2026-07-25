import uuid
from datetime import datetime
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import auth, models, schemas
from app.meta_utils import fetch_meta_page, subscribe_page_to_webhook
from app.repositories import customer_repo, page_repo, subscription_repo, payment_repo
from app.services_admin import audit_service


def register_page(db: Session, customer_id: uuid.UUID, data: schemas.PageCreate,
                  admin: models.Admin) -> dict:
    """Register a page with real Meta verification — refuses to create the row
    if the Graph API call fails. Also creates the BusinessProfile and subscribes
    the page to the `messages` webhook field, then records an AdminAction."""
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

    business_profile = models.BusinessProfile(page_id=page.id, business_name=page_name)
    db.add(business_profile)
    db.commit()
    db.refresh(business_profile)

    webhook_subscribed, webhook_note = subscribe_page_to_webhook(meta_page_id, data.meta_page_access_token)

    audit_service.record(
        db, admin.id, "register_page", "page", str(page.id),
        {"page_name": page_name, "customer_id": str(customer_id), "meta_page_id": meta_page_id},
    )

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

    audit_service.record(
        db, admin.id,
        "activate_page" if active else "deactivate_page",
        "page", str(page_id),
        {"page_name": page.page_name, "is_active": active,
         "llm_cascaded_off": llm_cascaded},
    )
    return page


def set_llm_enabled(db: Session, page_id: uuid.UUID, enabled: bool,
                    admin: models.Admin) -> models.Page:
    """Bottom of the hierarchy — nothing to cascade. Activating requires the
    parent page AND its customer to both be active."""
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")

    if bool(page.llm_enabled) == enabled:
        return page

    if enabled:
        if not page.is_active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot enable LLM on a deactivated page. Activate the page first.",
            )
        if not page.customer.is_active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot enable LLM while the parent customer is deactivated. Activate the customer first.",
            )
        page.llm_activated_at = datetime.utcnow()

    page.llm_enabled = enabled
    db.commit()
    db.refresh(page)

    audit_service.record(
        db, admin.id,
        "activate_llm" if enabled else "deactivate_llm",
        "page", str(page_id),
        {"page_name": page.page_name, "llm_enabled": enabled},
    )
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

    audit_service.record(
        db, admin.id, "delete_page", "page", str(page_id),
        {
            "page_name": page_name,
            "customer_id": customer_id,
            "cascade": {
                "subscriptions": subs_deleted,
                "payments": payments_deleted,
                "business_profile": bp_deleted,
            },
        },
    )
    return {
        "status": "success",
        "message": f"Page '{page_name}' deleted",
        "cascade": {
            "subscriptions": subs_deleted,
            "payments": payments_deleted,
            "business_profile": bp_deleted,
        },
    }
