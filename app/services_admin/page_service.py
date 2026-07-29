import uuid
from datetime import datetime
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import auth, models, schemas
from app.meta_utils import fetch_meta_page, subscribe_page_to_webhook
from app.repositories import customer_repo, page_repo, subscription_repo, business_profile_repo


def register_page(db: Session, customer_id: uuid.UUID, data: schemas.PageCreate,
                  admin: models.Admin) -> dict:
    """Register a page without Meta credentials. Meta is connected separately via connect_meta().
    Creates the Page and seeds its BusinessProfile with any provided business info."""
    customer = customer_repo.get_by_id(db, customer_id)
    if not customer:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")

    if page_repo.get_by_username(db, data.page_username):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Page username already exists",
        )

    page = models.Page(
        customer_id=customer.id,
        business_name=data.business_name,
        page_name=data.business_name,  # display name until Meta is connected
        page_username=data.page_username,
        page_password_hash=auth.hash_password(data.page_password),
        is_meta_connected=False,
    )
    page = page_repo.create(db, page)

    bp_fields = {
        k: v for k, v in {
            "business_address": data.business_address,
            "delivery_charge_default": data.delivery_charge_default,
            "delivery_area_overrides": data.delivery_area_overrides,
            "max_delivery_days": data.max_delivery_days,
            "return_policy": data.return_policy,
            "cod_enabled": data.cod_enabled,
            "accepted_payment_methods": data.accepted_payment_methods,
        }.items() if v is not None
    }
    business_profile = models.BusinessProfile(page_id=page.id, **bp_fields)
    db.add(business_profile)
    db.commit()
    db.refresh(business_profile)

    return {
        "status": "success",
        "message": f"Page '{data.business_name}' registered. Connect Meta credentials when ready.",
        "page_id": page.id,
        "business_name": page.business_name,
        "page_username": page.page_username,
        "is_meta_connected": False,
    }


def connect_meta(db: Session, page_id: uuid.UUID, data: schemas.PageMetaConnect,
                 admin: models.Admin) -> dict:
    """Connect Meta credentials to an existing page. Calls Graph API to verify the
    access token and fetch the real Facebook page name + page ID, then subscribes
    the page to the messages webhook."""
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")

    page_info = fetch_meta_page(data.meta_page_access_token)
    meta_page_name = page_info.get("name")
    meta_page_id = page_info.get("id")

    page_repo.update_meta(db, page, {
        "meta_app_id": data.meta_app_id,
        "meta_app_secret": data.meta_app_secret,
        "meta_page_id": meta_page_id,
        "meta_page_access_token": data.meta_page_access_token,
        "meta_webhook_verify_token": data.meta_webhook_verify_token,
        "page_name": meta_page_name,
        "is_meta_connected": True,
        "meta_connection_verified_at": datetime.utcnow(),
    })

    webhook_subscribed, webhook_note = subscribe_page_to_webhook(meta_page_id, data.meta_page_access_token)

    return {
        "status": "success",
        "message": f"Meta connected for '{meta_page_name}'.",
        "page_id": page.id,
        "page_name": meta_page_name,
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

    if not active and page.llm_enabled:
        page.llm_enabled = False

    page.is_active = active
    db.commit()
    db.refresh(page)

    return page


def delete_page(db: Session, page_id: uuid.UUID, admin: models.Admin) -> dict:
    """Delete a page and cascade its children (subscriptions → business_profile → page)."""
    page = page_repo.get_by_id(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")

    subs_deleted = subscription_repo.delete_by_pages(db, [page_id])

    bp_deleted = business_profile_repo.delete_by_page_id(db, page_id)
    db.commit()

    page_name = page.page_name
    db.delete(page)
    db.commit()

    return {
        "status": "success",
        "message": f"Page '{page_name}' deleted",
        "cascade": {
            "subscriptions": subs_deleted,
            "business_profile": bp_deleted,
        },
    }
