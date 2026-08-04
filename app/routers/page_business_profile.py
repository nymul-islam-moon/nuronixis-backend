"""Business profile management for page owners.

Page owners must complete their business profile after first login.
This includes: address, delivery charges, payment methods, return policy, etc.
"""
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from app.database import get_db
from app.auth import get_current_page
from app import models, schemas
from app.repositories import business_profile_repo
from app.api_response import ok

router = APIRouter(prefix="/page/business-info", tags=["page-business-info"])


def _is_profile_complete(profile: models.BusinessProfile) -> bool:
    """Check if business profile has all required fields filled."""
    required_fields = [
        profile.business_address,
        profile.delivery_charge_default,
        profile.max_delivery_days,
        profile.return_policy,
        profile.accepted_payment_methods,
    ]
    # cod_enabled can be False (falsy but valid), so don't check it in this list
    return all(field is not None for field in required_fields)


@router.get("")
def get_business_profile(page: models.Page = Depends(get_current_page),
                         db: Session = Depends(get_db)):
    """Get current business profile + completion status."""
    profile = business_profile_repo.get_by_page_id(db, page.id)
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                          detail="Business profile not found")

    is_complete = _is_profile_complete(profile)

    # Find missing required fields
    missing_fields = []
    if not profile.business_address:
        missing_fields.append("business_address")
    if profile.delivery_charge_default is None:
        missing_fields.append("delivery_charge_default")
    if not profile.max_delivery_days:
        missing_fields.append("max_delivery_days")
    if not profile.return_policy:
        missing_fields.append("return_policy")
    if not profile.accepted_payment_methods:
        missing_fields.append("accepted_payment_methods")

    return ok({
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
    }, "Business profile retrieved.")


@router.post("")
def create_or_update_business_profile(data: schemas.BusinessProfileUpdate,
                                       page: models.Page = Depends(get_current_page),
                                       db: Session = Depends(get_db)):
    """Create or update business profile. All required fields must be provided.

    Required fields:
    - business_address: Shop address
    - delivery_charge_default: Default delivery fee (BDT)
    - max_delivery_days: Maximum delivery time in days
    - return_policy: Return/refund policy text
    - cod_enabled: Cash on Delivery enabled?
    - accepted_payment_methods: [{"method": "bkash", "number": "017..."}, ...]

    Optional fields:
    - delivery_area_overrides: Area-specific fees [{"area": "Dhaka", "charge": 60}, ...]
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

    return ok({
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
    }, "Business profile saved.")


@router.get("/status")
def check_profile_status(page: models.Page = Depends(get_current_page),
                         db: Session = Depends(get_db)):
    """Quick check: is business profile complete?

    Returns: { is_complete: bool, missing_fields: [] }
    Frontend uses this to decide: redirect to profile form or go to dashboard.
    """
    profile = business_profile_repo.get_by_page_id(db, page.id)
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                          detail="Business profile not found")

    is_complete = _is_profile_complete(profile)

    missing_fields = []
    if not profile.business_address:
        missing_fields.append("business_address")
    if profile.delivery_charge_default is None:
        missing_fields.append("delivery_charge_default")
    if not profile.max_delivery_days:
        missing_fields.append("max_delivery_days")
    if not profile.return_policy:
        missing_fields.append("return_policy")
    if not profile.accepted_payment_methods:
        missing_fields.append("accepted_payment_methods")

    return ok({
        "is_complete": is_complete,
        "missing_fields": missing_fields,
    }, "Profile status checked.")
