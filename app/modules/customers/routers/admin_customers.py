"""Super admin: erase everything stored about one customer of a Page.

Customer details are not kept in the system any more (orders go to the owner's Google Sheet and the
customer's details to the super admin's Customers sheet), so this is the only customer endpoint left:
data deletion requests that arrive outside Messenger."""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db

router = APIRouter(prefix="/api/admin", tags=["admin-customers"])


@router.delete("/pages/{page_id}/customers/{psid}/data")
def erase_customer_data(
    page_id: uuid.UUID,
    psid: str,
    phone: list[str] = Query(default=[]),
    admin: models.Admin = Depends(auth.get_current_admin),
    db: Session = Depends(get_db),
):
    """Erase the customer's orders, conversation data and waiting lists, and their row in the super admin's
    Customers sheet (found by the phone numbers of their orders still in the system, plus any `phone` given)."""
    from app.modules.customers.services import customer_erasure
    from app.modules.pages.services import page_service
    page = page_service.get_page(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found.")
    summary = customer_erasure.erase_customer(db, page, psid, phone)
    return ok(summary, "Customer data erased.")
