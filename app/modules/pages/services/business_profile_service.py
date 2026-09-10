"""Business profile service — business logic layer."""
from sqlalchemy.orm import Session
from fastapi import HTTPException, status
from app import models, schemas
from app.modules.pages.repositories import business_profile_repo
from app.modules.pages.services.business_types import BUSINESS_TYPES
from app.modules.pages.services import address_fields


def _validate_weight_tiers(tiers: list) -> list:
    """Enforce shape: list of {max_kg, charge}. Sort ascending with null last.
    Empty list allowed (feature disabled). Raises HTTPException on bad shape."""
    if not isinstance(tiers, list):
        raise HTTPException(status_code=400, detail="delivery_weight_tiers must be a list")
    cleaned = []
    for row in tiers:
        if not isinstance(row, dict) or "charge" not in row:
            raise HTTPException(status_code=400, detail="each tier needs 'charge'")
        max_kg = row.get("max_kg")
        if max_kg is not None:
            try:
                max_kg = float(max_kg)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="max_kg must be number or null")
            if max_kg <= 0:
                raise HTTPException(status_code=400, detail="max_kg must be > 0")
        try:
            charge = float(row["charge"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="charge must be number")
        if charge < 0:
            raise HTTPException(status_code=400, detail="charge must be >= 0")
        cleaned.append({"max_kg": max_kg, "charge": charge})
    cleaned.sort(key=lambda t: (t["max_kg"] is None, t["max_kg"] or 0))
    return cleaned


def _is_profile_complete(profile: models.BusinessProfile) -> bool:
    return all([
        profile.business_address,
        profile.delivery_charge_default is not None,
        profile.max_delivery_days,
        profile.return_policy,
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
    if not profile.return_policy:
        missing.append("return_policy")
    if not profile.accepted_payment_methods:
        missing.append("accepted_payment_methods")
    if not profile.business_types:
        missing.append("business_types")
    return missing


def _profile_dict(profile: models.BusinessProfile) -> dict:
    return {
        "business_address": profile.business_address,
        "contact_phone": profile.contact_phone,
        "delivery_charge_default": float(profile.delivery_charge_default) if profile.delivery_charge_default else None,
        "delivery_area_overrides": profile.delivery_area_overrides or [],
        "max_delivery_days": profile.max_delivery_days,
        "restock_eta_days": profile.restock_eta_days,
        "delivery_weight_tiers": profile.delivery_weight_tiers or [],
        "backorder_enabled": profile.backorder_enabled or False,
        "backorder_extra_days": profile.backorder_extra_days if profile.backorder_extra_days is not None else 7,
        "return_policy": profile.return_policy,
        "cod_enabled": profile.cod_enabled or False,
        "accepted_payment_methods": profile.accepted_payment_methods or [],
        "business_types": profile.business_types or [],
        "address_field_config": address_fields.normalize_config(profile.address_field_config),
        "created_at": profile.created_at,
        "updated_at": profile.updated_at,
    }


def get_business_profile(db: Session, page: models.Page) -> dict:
    profile = business_profile_repo.get_by_page_id(db, page.id)
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Business profile not found")
    return {
        "profile": _profile_dict(profile),
        "is_complete": _is_profile_complete(profile),
        "missing_fields": _get_missing_fields(profile),
    }


def update_business_profile(db: Session, page: models.Page, data) -> dict:
    profile = business_profile_repo.get_by_page_id(db, page.id)
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Business profile not found")

    if data.business_address is not None:
        profile.business_address = data.business_address
    if data.contact_phone is not None:
        profile.contact_phone = data.contact_phone
    if data.delivery_charge_default is not None:
        profile.delivery_charge_default = data.delivery_charge_default
    if data.max_delivery_days is not None:
        profile.max_delivery_days = data.max_delivery_days
    if data.return_policy is not None:
        profile.return_policy = data.return_policy
    if data.cod_enabled is not None:
        profile.cod_enabled = data.cod_enabled
    if data.accepted_payment_methods is not None:
        profile.accepted_payment_methods = data.accepted_payment_methods
    if data.delivery_area_overrides is not None:
        profile.delivery_area_overrides = data.delivery_area_overrides
    if data.restock_eta_days is not None:
        profile.restock_eta_days = data.restock_eta_days
    if data.delivery_weight_tiers is not None:
        profile.delivery_weight_tiers = _validate_weight_tiers(data.delivery_weight_tiers)
    if data.backorder_enabled is not None:
        profile.backorder_enabled = bool(data.backorder_enabled)
    if data.backorder_extra_days is not None:
        if int(data.backorder_extra_days) < 0:
            raise HTTPException(status_code=400, detail="backorder_extra_days must be >= 0")
        profile.backorder_extra_days = int(data.backorder_extra_days)
    if data.business_types is not None:
        # Validate keys
        valid_keys = {t["key"] for t in BUSINESS_TYPES}
        profile.business_types = [k for k in data.business_types if k in valid_keys]
    if data.address_field_config is not None:
        try:
            profile.address_field_config = address_fields.validate_config(data.address_field_config)
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    db.commit()
    db.refresh(profile)

    return {
        "message": "Business profile updated successfully.",
        "is_complete": _is_profile_complete(profile),
        "profile": _profile_dict(profile),
    }


def check_profile_completion_status(db: Session, page: models.Page) -> dict:
    profile = business_profile_repo.get_by_page_id(db, page.id)
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Business profile not found")
    return {
        "is_complete": _is_profile_complete(profile),
        "missing_fields": _get_missing_fields(profile),
    }
