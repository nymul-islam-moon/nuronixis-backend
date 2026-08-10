"""Business profile service — business logic layer.

Page owners manage their business profile (address, delivery, payment methods).
This service handles validation and completion checks.
"""
from sqlalchemy.orm import Session
from fastapi import HTTPException, status
from app import models, schemas
from app.repositories import business_profile_repo


def _is_profile_complete(profile: models.BusinessProfile) -> bool:
    """Check if business profile has all required fields filled."""
    required_fields = [
        profile.business_address,
        profile.delivery_charge_default,
        profile.max_delivery_days,
        profile.return_policy,
        profile.accepted_payment_methods,
    ]
    return all(field is not None for field in required_fields)


def _get_missing_fields(profile: models.BusinessProfile) -> list[str]:
    """Return list of missing required fields."""
    missing = []
    if not profile.business_address:
        missing.append("business_address")
    if profile.delivery_charge_default is None:
        missing.append("delivery_charge_default")
    if not profile.max_delivery_days:
        missing.append("max_delivery_days")
    if not profile.return_policy:
        missing.append("return_policy")
    if not profile.accepted_payment_methods:
        missing.append("accepted_payment_methods")
    return missing


def get_business_profile(db: Session, page: models.Page) -> dict:
    """Get business profile with completion status.

    Returns: {
        profile: {...},
        is_complete: bool,
        missing_fields: [...]
    }
    """
    profile = business_profile_repo.get_by_page_id(db, page.id)
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                          detail="Business profile not found")

    is_complete = _is_profile_complete(profile)
    missing_fields = _get_missing_fields(profile)

    return {
        "profile": {
            "business_address": profile.business_address,
            "delivery_charge_default": float(profile.delivery_charge_default) if profile.delivery_charge_default else None,
            "delivery_area_overrides": profile.delivery_area_overrides or [],
            "max_delivery_days": profile.max_delivery_days,
            "return_policy": profile.return_policy,
            "cod_enabled": profile.cod_enabled or False,
            "accepted_payment_methods": profile.accepted_payment_methods or [],
            "created_at": profile.created_at,
            "updated_at": profile.updated_at,
        },
        "is_complete": is_complete,
        "missing_fields": missing_fields,
    }


def update_business_profile(db: Session, page: models.Page,
                           data: schemas.BusinessProfileUpdate) -> dict:
    """Update business profile with all required fields.

    Returns: {
        message: str,
        is_complete: bool,
        profile: {...}
    }
    """
    profile = business_profile_repo.get_by_page_id(db, page.id)
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                          detail="Business profile not found")

    # Update all fields
    profile.business_address = data.business_address
    profile.delivery_charge_default = data.delivery_charge_default
    profile.max_delivery_days = data.max_delivery_days
    profile.return_policy = data.return_policy
    profile.cod_enabled = data.cod_enabled
    profile.accepted_payment_methods = data.accepted_payment_methods
    if data.delivery_area_overrides:
        profile.delivery_area_overrides = data.delivery_area_overrides

    db.commit()
    db.refresh(profile)

    is_complete = _is_profile_complete(profile)

    return {
        "message": "Business profile updated successfully.",
        "is_complete": is_complete,
        "profile": {
            "business_address": profile.business_address,
            "delivery_charge_default": float(profile.delivery_charge_default),
            "delivery_area_overrides": profile.delivery_area_overrides or [],
            "max_delivery_days": profile.max_delivery_days,
            "return_policy": profile.return_policy,
            "cod_enabled": profile.cod_enabled,
            "accepted_payment_methods": profile.accepted_payment_methods,
            "created_at": profile.created_at,
            "updated_at": profile.updated_at,
        },
    }


def check_profile_completion_status(db: Session, page: models.Page) -> dict:
    """Quick check for profile completion.

    Used by frontend on login to decide: redirect to form or go to dashboard.

    Returns: {
        is_complete: bool,
        missing_fields: [...]
    }
    """
    profile = business_profile_repo.get_by_page_id(db, page.id)
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                          detail="Business profile not found")

    is_complete = _is_profile_complete(profile)
    missing_fields = _get_missing_fields(profile)

    return {
        "is_complete": is_complete,
        "missing_fields": missing_fields,
    }
