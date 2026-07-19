import uuid
from typing import List
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import auth, models, schemas
from app.repositories import customer_repo, page_repo
from app.services_admin import audit_service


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
        company_name=data.company_name,
        primary_contact_name=data.primary_contact_name,
        primary_contact_phone=data.primary_contact_phone,
        primary_contact_email=data.primary_contact_email,
        company_address=data.company_address,
        company_city=data.company_city,
        company_country=data.company_country,
        company_phone=data.company_phone,
        billing_email=data.billing_email or data.email,
        account_status="active",
        account_verified=True,
    )
    return customer_repo.create(db, customer)


def delete_customer(db: Session, customer_id: uuid.UUID, admin: models.Admin) -> None:
    customer = get_customer(db, customer_id)
    page_repo.delete_by_customer(db, customer_id)
    customer_repo.delete(db, customer)
    audit_service.record(
        db, admin.id, "delete_customer", "customer", str(customer_id),
        {"email": customer.email},
    )
