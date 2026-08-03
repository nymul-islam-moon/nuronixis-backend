import secrets
import string
import uuid
from typing import List, Optional, Tuple
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import auth, models, schemas
from app.repositories import customer_repo, page_repo


def _generate_password(length: int = 16) -> str:
    upper = string.ascii_uppercase
    lower = string.ascii_lowercase
    digits = string.digits
    special = "!@#$%^&*()-_=+[]{}|;:,.<>?"
    # Guarantee at least one of each category
    mandatory = [
        secrets.choice(upper),
        secrets.choice(upper),
        secrets.choice(lower),
        secrets.choice(lower),
        secrets.choice(digits),
        secrets.choice(digits),
        secrets.choice(special),
        secrets.choice(special),
    ]
    alphabet = upper + lower + digits + special
    rest = [secrets.choice(alphabet) for _ in range(length - len(mandatory))]
    pool = mandatory + rest
    secrets.SystemRandom().shuffle(pool)
    return "".join(pool)


def list_customers(db: Session) -> List[models.Customer]:
    return customer_repo.list_all(db)


def list_customers_paginated(
    db: Session, offset: int, limit: int, search: Optional[str] = None
) -> Tuple[List[models.Customer], int]:
    items = customer_repo.list_paginated(db, offset, limit, search)
    total = customer_repo.count_filtered(db, search)
    return items, total


def get_stats(db: Session) -> dict:
    return customer_repo.count_stats(db)


def update_customer(db: Session, customer_id: uuid.UUID, data: schemas.CustomerUpdate) -> models.Customer:
    customer = get_customer(db, customer_id)
    changes = {k: v for k, v in data.model_dump().items() if v is not None}
    if "email" in changes and changes["email"] != customer.email:
        if customer_repo.get_by_email(db, changes["email"]):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A customer with this email already exists.",
            )
    return customer_repo.update(db, customer, changes)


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

    return customer


def reset_password(db: Session, customer_id: uuid.UUID,
                   admin: models.Admin) -> tuple[models.Customer, str]:
    """Auto-generate a new password, store the hash, return the plaintext once."""
    customer = get_customer(db, customer_id)
    new_password = _generate_password()
    customer_repo.update(db, customer, {"password": auth.hash_password(new_password)})
    return customer, new_password


def delete_customer(db: Session, customer_id: uuid.UUID, admin: models.Admin) -> None:
    customer = get_customer(db, customer_id)

    page_repo.delete_by_customer(db, customer_id)
    customer_repo.delete(db, customer)


# ─── Customer-facing (login + dashboard) ────────────────────────────────────

def login(db: Session, credentials: schemas.CustomerLogin) -> dict:
    """Authenticate a customer against the customers table. Raises 401/403 on
    bad credentials or a deactivated account, otherwise returns an access
    token dict ready for the router to wrap in ok()."""
    customer = customer_repo.get_by_email(db, credentials.email)
    if not customer or not auth.verify_password(credentials.password, customer.password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )
    if not customer.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is deactivated. Contact admin.",
        )
    # Search cache is per-page and TTL-expired; no per-customer clear needed on login.
    access_token = auth.create_access_token({"email": customer.email, "type": "customer"})
    return {"access_token": access_token, "token_type": "bearer"}


def dashboard(db: Session, customer: models.Customer) -> dict:
    """Build the customer-dashboard payload from the customer's pages."""
    pages = page_repo.list_by_customer(db, customer.id)
    return {
        "customer": {
            "id": customer.id,
            "email": customer.email,
            "name": customer.name,
            "phone": customer.phone,
        },
        "meta_status": "Successfully connected to Meta" if pages else "No Meta page connected",
        "pages": [
            {
                "id": p.id,
                "page_name": p.page_name,
                "page_username": p.page_username,
                "meta_page_id": p.meta_page_id,
                "is_active": p.is_active,
                "is_meta_connected": p.is_meta_connected,
                "llm_enabled": p.llm_enabled,
            }
            for p in pages
        ],
    }
