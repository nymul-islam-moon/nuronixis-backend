"""Business profile router — HTTP endpoints (thin layer)."""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.auth import get_current_page
from app import models, schemas
from app.modules.pages.services import business_profile_service
from app.modules.pages.services.business_types import BUSINESS_TYPES
from app.core.api_response import ok

router = APIRouter(prefix="/api/page/business-info", tags=["page-business-info"])


@router.get("")
def get_business_profile(page: models.Page = Depends(get_current_page),
                         db: Session = Depends(get_db)):
    """Get current business profile + completion status."""
    result = business_profile_service.get_business_profile(db, page)
    return ok(result, "Business profile retrieved.")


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
    result = business_profile_service.update_business_profile(db, page, data)
    return ok(result, "Business profile saved.")


@router.get("/types")
def list_business_types():
    """Predefined business type catalogue for the multi-select UI (no auth needed)."""
    return ok(BUSINESS_TYPES, "Business types retrieved.")


@router.get("/status")
def check_profile_status(page: models.Page = Depends(get_current_page),
                         db: Session = Depends(get_db)):
    """Quick check: is business profile complete?

    Returns: { is_complete: bool, missing_fields: [] }
    Frontend uses this to decide: redirect to profile form or go to dashboard.
    """
    result = business_profile_service.check_profile_completion_status(db, page)
    return ok(result, "Profile status checked.")
