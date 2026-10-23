"""Business profile router — HTTP endpoints (thin layer).

GET "" and POST "" were removed (terms-gate fix): they duplicated
page.py's GET/PUT /api/page/business-info against the same BusinessProfile
row, but via a schema/service path that never checked terms_accepted,
letting a profile be completed without accepting Terms & Conditions.
page.py's PUT is the only write path now — see its terms gate. GET "" was
already shadowed/unreachable (page.router is registered first in main.py
with the same route), so removing it changes nothing observable.
"""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.auth import get_current_page
from app import models
from app.modules.pages.services import business_profile_service
from app.modules.pages.services.business_types import BUSINESS_TYPES
from app.core.api_response import ok

router = APIRouter(prefix="/api/page/business-info", tags=["page-business-info"])


@router.get("/types")
def list_business_types(page: models.Page = Depends(get_current_page)):
    """Predefined business type catalogue for the multi-select UI (page owner only)."""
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
