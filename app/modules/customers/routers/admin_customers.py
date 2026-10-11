"""Admin-only CustomerCheckoutInfo management.

Lists the saved checkout rows across all pages (or a specific page) and
allows hard-delete of a single row or every row for a given page.
Customer conversation history in Messenger is untouched — this only
removes the pre-fill / autofill memory."""
from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.modules.customers.repositories import customer_checkout_info_repo


router = APIRouter(prefix="/api/admin", tags=["admin-customers"])


def _serialize(row: models.CustomerCheckoutInfo, page_name: Optional[str]) -> dict:
    address_parts = [
        row.street_address, row.landmark, row.union_area,
        row.upazila, row.district, row.post_code,
    ]
    address = ", ".join(p for p in address_parts if p)
    return {
        "id": str(row.id),
        "page_id": str(row.page_id),
        "page_name": page_name,
        "psid": row.psid,
        "customer_name": row.customer_name,
        "contact_phone": row.contact_phone,
        "payment_phone": row.payment_phone,
        "address": address,
        "district": row.district,
        "upazila": row.upazila,
        "union_area": row.union_area,
        "post_code": row.post_code,
        "street_address": row.street_address,
        "landmark": row.landmark,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@router.get("/customers")
def list_customers(
    page_id: Optional[str] = Query(None, description="UUID or 'all'"),
    admin: models.Admin = Depends(auth.get_current_admin),
    db: Session = Depends(get_db),
):
    """List all saved checkout rows, optionally filtered to one page.
    page_id='all' or omitted returns every row."""
    page_uuid: Optional[uuid.UUID] = None
    if page_id and page_id.lower() != "all":
        try:
            page_uuid = uuid.UUID(page_id)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="page_id must be a valid UUID or 'all'.",
            )

    rows = customer_checkout_info_repo.list_all(db, page_uuid)
    pages = {
        p.id: p.page_name
        for p in db.query(models.Page.id, models.Page.page_name).all()
    }
    return ok([_serialize(r, pages.get(r.page_id)) for r in rows])


@router.delete("/customers/{customer_id}")
def delete_customer(
    customer_id: str,
    admin: models.Admin = Depends(auth.get_current_admin),
    db: Session = Depends(get_db),
):
    try:
        cid = uuid.UUID(customer_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="customer_id must be a valid UUID.",
        )
    deleted = customer_checkout_info_repo.delete_by_id(db, cid)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Customer row not found.",
        )
    db.commit()
    return ok({"deleted": 1}, "Customer removed.")


@router.delete("/pages/{page_id}/customers")
def delete_all_for_page(
    page_id: str,
    admin: models.Admin = Depends(auth.get_current_admin),
    db: Session = Depends(get_db),
):
    try:
        pid = uuid.UUID(page_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="page_id must be a valid UUID.",
        )
    count = customer_checkout_info_repo.delete_all_for_page(db, pid)
    db.commit()
    return ok({"deleted": count}, f"Removed {count} customer row(s).")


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
