"""Business profile service — business logic layer."""
from sqlalchemy.orm import Session
from fastapi import HTTPException, status
from app import models
from app.modules.pages.repositories import business_profile_repo


def _is_profile_complete(profile: models.BusinessProfile) -> bool:
    return all([
        profile.business_address,
        profile.delivery_charge_default is not None,
        profile.max_delivery_days,
        profile.accepted_payment_methods,
        profile.business_types,          # at least one type must be selected
    ])


def _get_missing_fields(profile: models.BusinessProfile) -> list[str]:
    missing = []
    if not profile.business_address:
        missing.append("business_address")
    if profile.delivery_charge_default is None:
        missing.append("delivery_charge_default")
    if not profile.max_delivery_days:
        missing.append("max_delivery_days")
    if not profile.accepted_payment_methods:
        missing.append("accepted_payment_methods")
    if not profile.business_types:
        missing.append("business_types")
    return missing


def check_profile_completion_status(db: Session, page: models.Page) -> dict:
    profile = business_profile_repo.get_by_page_id(db, page.id)
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Business profile not found")
    return {
        "is_complete": _is_profile_complete(profile),
        "missing_fields": _get_missing_fields(profile),
    }


def remembers_customers(db: Session, page_id) -> bool:
    """Whether the Page keeps approved customers' details for faster checkout (default yes)."""
    from app.modules.pages.repositories import business_profile_repo
    profile = business_profile_repo.get_by_page_id(db, page_id)
    return True if profile is None else bool(profile.remember_customers)


def get_by_page_id(db, page_id):
    """The page's business profile, or None."""
    from app.modules.pages.repositories import business_profile_repo
    return business_profile_repo.get_by_page_id(db, page_id)
