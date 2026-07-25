import secrets
import string
import uuid
from typing import List
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import auth, models, schemas
from app.repositories import customer_repo, page_repo, subscription_repo, payment_repo
from app.services_admin import audit_service


def _generate_password(length: int = 12) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def list_customers(db: Session) -> List[models.Customer]:
    return customer_repo.list_all(db)


def get_customer(db: Session, customer_id: uuid.UUID) -> models.Customer:
    c = customer_repo.get_by_id(db, customer_id)
    if not c:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
    return c


def create_customer(db: Session, data: schemas.CustomerCreate) -> models.Customer:
    if customer_repo.get_by_email(db, data.email):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A customer with this email already exists.",
        )
    customer = models.Customer(
        email=data.email,
        password=auth.hash_password(data.password),
        name=data.name,
        phone=data.phone,
    )
    return customer_repo.create(db, customer)


def set_active(db: Session, customer_id: uuid.UUID, active: bool,
               admin: models.Admin) -> models.Customer:
    """Activation is a single-row flip. Deactivation cascades DOWN — every page
    owned by this customer is also set is_active=False AND llm_enabled=False in
    the same request. Reactivating the customer does NOT reactivate the pages
    or the LLM; the admin must flip each one back on explicitly."""
    customer = get_customer(db, customer_id)
    if bool(customer.is_active) == active:
        return customer

    cascade_info = {}
    if not active:
        pages = page_repo.list_by_customer(db, customer_id)
        pages_deactivated = 0
        llm_deactivated = 0
        for p in pages:
            if p.is_active:
                p.is_active = False
                pages_deactivated += 1
            if p.llm_enabled:
                p.llm_enabled = False
                llm_deactivated += 1
        cascade_info = {"pages_deactivated": pages_deactivated,
                        "llm_deactivated": llm_deactivated}

    customer.is_active = active
    db.commit()
    db.refresh(customer)

    audit_service.record(
        db, admin.id,
        "activate_customer" if active else "deactivate_customer",
        "customer", str(customer_id),
        {"email": customer.email, "is_active": active, "cascade": cascade_info},
    )
    return customer


def reset_password(db: Session, customer_id: uuid.UUID,
                   admin: models.Admin) -> tuple[models.Customer, str]:
    """Auto-generate a new password, store the hash, return the plaintext once."""
    customer = get_customer(db, customer_id)
    new_password = _generate_password()
    customer_repo.update(db, customer, {"password": auth.hash_password(new_password)})
    audit_service.record(
        db, admin.id, "reset_customer_password", "customer", str(customer_id),
        {"email": customer.email},
    )
    return customer, new_password


def delete_customer(db: Session, customer_id: uuid.UUID, admin: models.Admin) -> None:
    customer = get_customer(db, customer_id)

    # Cascade: payments → subscriptions → pages → customer.
    # Order matters — each parent must be gone before its child ref is dropped.
    page_ids = [p.id for p in page_repo.list_by_customer(db, customer_id)]
    sub_ids = subscription_repo.ids_for_pages(db, page_ids)
    payments_deleted = payment_repo.delete_by_subscriptions(db, sub_ids)
    subs_deleted = subscription_repo.delete_by_pages(db, page_ids)
    pages_deleted = page_repo.delete_by_customer(db, customer_id)
    customer_repo.delete(db, customer)

    audit_service.record(
        db, admin.id, "delete_customer", "customer", str(customer_id),
        {
            "email": customer.email,
            "cascade": {
                "pages": pages_deleted,
                "subscriptions": subs_deleted,
                "payments": payments_deleted,
            },
        },
    )
