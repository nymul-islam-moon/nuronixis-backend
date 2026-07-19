import uuid
from datetime import datetime
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import auth, models, schemas
from app.meta_utils import fetch_meta_page, subscribe_page_to_webhook
from app.repositories import customer_repo, page_repo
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
