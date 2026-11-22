"""Page routes — /page/*

Per-page operator endpoints. Authed via `auth.get_current_page` (PageBearer JWT
scheme). All data access is scoped to the authenticated Page — Products, Orders
and ConversationSessions all belong to a single Page, so a merchant with two
pages sees two independent catalogs and customer bases.
"""
from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Query, status
from sqlalchemy.orm import Session

from app import models, schemas
from app.core import auth, rate_limiting
from app.core.database import get_db
from app.core.api_response import ApiResponse, ok
from app.modules.pages.repositories import page_operator_repo
from app.modules.pages.services import address_fields as _addr_fields
from app.modules.pages.services import page_service
from app.modules.ops.services import qa_access
from app.modules.pages.services import profile_picture_service
import logging

logger = logging.getLogger(__name__)


router = APIRouter(prefix="/api/page", tags=["page"])


def _get_or_create_business_profile(db: Session, page: models.Page) -> models.BusinessProfile:
    bp = page_operator_repo.get_business_profile(db, page.id)
    if not bp:
        from app.modules.pages.services.address_fields import DEFAULT_ADDRESS_FIELD_CONFIG
        bp = models.BusinessProfile(
            page_id=page.id,
            address_field_config=list(DEFAULT_ADDRESS_FIELD_CONFIG),
        )
        db.add(bp)
        db.commit()
        db.refresh(bp)
    return bp


def _business_info_payload(bp: models.BusinessProfile) -> dict:
    return {
        "business_address": bp.business_address,
        "contact_phone": bp.contact_phone,
        "delivery_charge_default": float(bp.delivery_charge_default) if bp.delivery_charge_default is not None else None,
        "delivery_area_overrides": bp.delivery_area_overrides or [],
        "max_delivery_days": bp.max_delivery_days,
        "cod_enabled": bp.cod_enabled,
        "accepted_payment_methods": bp.accepted_payment_methods or [],
        "business_types": bp.business_types or [],
        "main_products": bp.main_products,
        "address_field_config": _addr_fields.normalize_config(bp.address_field_config),
        "backorder_enabled": bp.backorder_enabled,
        "backorder_extra_days": bp.backorder_extra_days,
        "terms_accepted": bp.terms_accepted,
        "terms_accepted_at": bp.terms_accepted_at,
    }


# ==================== AUTH ====================
@router.get("/me")
def page_me(background_tasks: BackgroundTasks, page: models.Page = Depends(auth.get_current_page)):
    # Pages connected before N61 have no stored photo yet: fetch it in the
    # background (throttled by profile_picture_checked_at) so this call stays fast.
    if profile_picture_service.needs_refresh(page):
        background_tasks.add_task(profile_picture_service.refresh_in_background, page.id)
    return ok(
        {
            "id": page.id,
            "page_name": page.page_name,
            "profile_picture_url": page_service.profile_picture_url(page),
            "page_username": page.page_username,
            "meta_page_id": page.meta_page_id,
            "is_meta_connected": page.is_meta_connected,
            "llm_enabled": page.llm_enabled,
            "meta_connected_via": page.meta_connected_via,
            "meta_disconnect_reason": page.meta_disconnect_reason,
            "meta_disconnected_at": page.meta_disconnected_at,
            "created_at": page.created_at,
        },
        "Page profile retrieved.",
    )


# ==================== CONNECT FACEBOOK PAGE (Facebook Login for Business) ====================
@router.get("/meta/oauth/start")
def meta_oauth_start(page: models.Page = Depends(auth.get_current_page)):
    """URL of Meta's login dialog; the frontend sends the browser there."""
    from app.modules.pages.services import meta_oauth_service
    return ok({"url": meta_oauth_service.start_url(page)}, "Facebook login URL created.")


@router.get("/meta/oauth/selection")
def meta_oauth_selection(sid: str = Query(...), page: models.Page = Depends(auth.get_current_page)):
    """Pages the owner can choose from after logging in (no tokens)."""
    from app.modules.pages.services import meta_oauth_service
    return ok({"pages": meta_oauth_service.list_selection(sid, page)}, "Facebook Pages retrieved.")


@router.post("/meta/oauth/select")
def meta_oauth_select(data: schemas.MetaPageSelect, page: models.Page = Depends(auth.get_current_page),
                      db: Session = Depends(get_db)):
    from app.modules.pages.services import meta_oauth_service
    result = meta_oauth_service.select_page(db, page, data.selection_id, data.meta_page_id)
    return ok(result, "Facebook Page connected." if result["status"] == "connected" else "Facebook Page not connected.")


@router.post("/meta/disconnect")
def meta_disconnect(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    """Owner disconnects their Facebook Page (unsubscribe + erase credentials)."""
    result = page_service.disconnect_meta_for_page(db, page)
    return ok(result, result.get("message", "Facebook Page disconnected."))


@router.get("/me/delete-request")
def my_delete_request(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    from app.modules.pages.services import deletion_request_service as svc
    return ok(svc.payload(svc.get_for_page(db, page.id)), "Deletion request status.")


@router.post("/me/delete-request")
def create_delete_request(request: Request, page: models.Page = Depends(auth.get_current_page),
                          db: Session = Depends(get_db)):
    from app.modules.pages.services import deletion_request_service as svc
    qa_access.guard_test_target(request, db, page_id=page.id)
    return ok(svc.payload(svc.request(db, page.id)), "Your deletion request was sent. We will review it.")


@router.delete("/me/delete-request")
def cancel_delete_request(request: Request, page: models.Page = Depends(auth.get_current_page),
                          db: Session = Depends(get_db)):
    from app.modules.pages.services import deletion_request_service as svc
    qa_access.guard_test_target(request, db, page_id=page.id)
    svc.cancel(db, page.id)
    return ok({"status": "none"}, "Deletion request cancelled.")


@router.post("/me/delete-account")
@rate_limiting.limiter.limit(rate_limiting.LOGIN_RATE_LIMIT)
def delete_my_account(request: Request, data: schemas.PageAccountDelete,
                      page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    """Owner deletes their own account and ALL of its data (products, orders, customers,
    business profile, subscription, Meta connection). Needs the password and the Page name."""
    qa_access.guard_test_target(request, db, page_id=page.id)     # a QA token can never delete a Page
    page_service.delete_own_account(db, page, data.password, data.confirm_name)
    return ok(None, "Your account and all of its data were deleted.")


# ==================== MY ACCOUNT ====================
@router.get("/me/account", response_model=ApiResponse)
def my_account(page: models.Page = Depends(auth.get_current_page),
               db: Session = Depends(get_db)):
    """Page-owner account information."""
    payload = {
        "page_id": str(page.id),
        "page_name": page.page_name,
        "profile_picture_url": page_service.profile_picture_url(page),
        "page_username": page.page_username,
        "page_description": page.page_description,
        "llm_enabled": page.llm_enabled,
        "is_meta_connected": page.is_meta_connected,
        "meta_connected_via": page.meta_connected_via,
        "meta_disconnect_reason": page.meta_disconnect_reason,
        "meta_disconnected_at": page.meta_disconnected_at,
    }
    return ok(payload, "Account overview retrieved.")


# ==================== BUSINESS INFO ====================
# Single endpoint answers every business question an end customer might ask
# (location, delivery, payment, business types).
@router.get("/business-info", response_model=ApiResponse)
def get_business_info(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    bp = _get_or_create_business_profile(db, page)
    return ok(_business_info_payload(bp), "Business info retrieved.")


@router.put(
    "/business-info",
    response_model=ApiResponse,
    summary="Update business profile",
    description="""
Update the page's business profile. Send **only the fields you want to change** — omitted fields are left untouched.

---

### Field reference

| Field | Type | Description |
|---|---|---|
| `business_address` | string | Physical address shown to customers |
| `delivery_charge_default` | float | Default delivery fee (BDT) applied when no area override matches |
| `delivery_area_overrides` | list | Per-area delivery charges — see format below |
| `max_delivery_days` | int | Maximum delivery time in days |
| `cod_enabled` | bool | Whether Cash on Delivery is accepted |
| `accepted_payment_methods` | list | Mobile banking / card methods — see format below |

---

### `delivery_area_overrides` format
```json
[
  {"area": "Dhaka", "charge": 60},
  {"area": "Chittagong", "charge": 100},
  {"area": "Outside Dhaka", "charge": 150}
]
```

### `accepted_payment_methods` format
```json
[
  {"method": "bkash", "number": "01XXXXXXXXX"},
  {"method": "nagad", "number": "01XXXXXXXXX"},
  {"method": "rocket", "number": "01XXXXXXXXX"}
]
```

---

### Minimal example (enable LLM — required fields)
```json
{
  "business_address": "Dhaka, Bangladesh",
  "cod_enabled": true
}
```

### Full example
```json
{
  "business_address": "Mirpur-10, Dhaka, Bangladesh",
  "delivery_charge_default": 120,
  "delivery_area_overrides": [
    {"area": "Dhaka", "charge": 60},
    {"area": "Outside Dhaka", "charge": 150}
  ],
  "max_delivery_days": 4,
  "cod_enabled": true,
  "accepted_payment_methods": [
    {"method": "bkash", "number": "01339315497"},
    {"method": "nagad", "number": "01339315497"}
  ]
}
```
""",
)
def update_business_info(
    data: schemas.BusinessInfoUpdate,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    bp = _get_or_create_business_profile(db, page)
    payload = data.model_dump(exclude_unset=True)
    if "address_field_config" in payload:
        try:
            payload["address_field_config"] = _addr_fields.validate_config(
                payload["address_field_config"]
            )
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    # Terms gate: if the profile hasn't accepted yet, the payload must set
    # terms_accepted=True. Once accepted, further saves don't need to re-tick.
    incoming_terms = payload.get("terms_accepted")
    if not bp.terms_accepted and incoming_terms is not True:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You must accept the Terms & Conditions to save your business profile.",
        )
    if "main_products" in payload:
        payload["main_products"] = " ".join((payload["main_products"] or "").split()) or None
    if incoming_terms is True and not bp.terms_accepted:
        bp.terms_accepted_at = datetime.utcnow()
    for field, value in payload.items():
        if hasattr(bp, field):
            setattr(bp, field, value)
    db.commit()
    db.refresh(bp)
    return ok(_business_info_payload(bp), "Business info updated.")


# ==================== MESSAGES (in-memory) ====================


@router.get("/dashboard")
def dashboard_summary(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    """The shop home: products, orders, messages and notifications in one short summary."""
    from app.modules.pages.services import dashboard_service    # noqa: PLC0415
    return ok(dashboard_service.summary(db, page), "Dashboard summary.")
