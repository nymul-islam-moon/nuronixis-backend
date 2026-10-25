"""Page panel: customers the Page remembers for faster checkout — /api/page/saved-customers/*.

Name, phone and address of customers whose order the owner APPROVED, kept so
the order form is pre-filled next time (see customers/services/checkout_info_service).
Only this Page's own rows; the owner can remove one customer or clean up all.
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.modules.customers.repositories import customer_checkout_info_repo as repo
from app.modules.customers.services import checkout_info_service
from app.modules.ops.services import qa_access
from app.modules.pages.services import business_profile_service

router = APIRouter(prefix="/api/page/saved-customers", tags=["page-saved-customers"])


def _serialize(row: models.CustomerCheckoutInfo) -> dict:
    address = ", ".join(p for p in (row.street_address, row.landmark, row.union_area,
                                    row.upazila, row.district, row.post_code) if p)
    return {
        "id": str(row.id),
        "customer_name": row.customer_name,
        "phone": row.contact_phone,
        "address": address,
        "saved_at": (row.updated_at or row.created_at).isoformat() + "Z",
    }


@router.get("")
def list_saved(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    rows = repo.list_all(db, page.id)
    return ok({
        "items": [_serialize(r) for r in rows],
        "count": len(rows),
        "max": checkout_info_service.MAX_SAVED_PER_PAGE,
        "remember": business_profile_service.remembers_customers(db, page.id),
    }, "Saved customers retrieved.")


@router.delete("/{customer_id}")
def delete_one(customer_id: uuid.UUID, request: Request,
               page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    row = repo.get_for_page(db, page.id, customer_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Saved customer not found.")
    qa_access.guard_test_target(request, db, page_id=page.id, psid=row.psid)
    db.delete(row)
    db.commit()
    return ok(None, "Customer removed. They will fill the form again next time.")


@router.delete("")
def clean_up(request: Request, page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    qa_access.guard_test_target(request, db, page_id=page.id)   # a QA token may not clean up a whole Page
    n = repo.delete_all_for_page(db, page.id)
    db.commit()
    return ok({"deleted": n}, f"{n} saved customer(s) removed.")
