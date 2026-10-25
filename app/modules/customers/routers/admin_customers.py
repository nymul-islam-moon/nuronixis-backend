"""Admin: erase everything stored about one customer of a Page.

Used for data-deletion requests that arrive outside Messenger. Admins cannot list
or browse customers' saved details: the Page owner manages them in the Page panel
(customers/routers/page_saved_customers.py)."""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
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
    admin: models.Admin = Depends(auth.get_current_admin),
    db: Session = Depends(get_db),
):
    """Erase everything stored about one customer of a page (orders,
    checkout info, conversation data, waiting lists, logs). Used for data
    deletion requests that arrive outside Messenger."""
    from app.modules.customers.services import customer_erasure
    from app.modules.pages.services import page_service
    page = page_service.get_page(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found.")
    summary = customer_erasure.erase_customer(db, page, psid)
    return ok(summary, "Customer data erased.")
