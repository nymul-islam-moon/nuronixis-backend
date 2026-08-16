"""Merchant top-up request workflow (S6.M3).

Page owners submit a top-up request naming the SKU, amount, and payment
method / reference. Admin approves — which triggers the same purchase code
path as a direct admin-recorded purchase — or rejects with a note.
"""
import uuid
from datetime import datetime
from typing import List, Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.modules.billing.repositories import top_up_request_repo
from app.modules.billing.services import purchase_service
from app.modules.pages.services import page_service
from app.schemas_admin import TopUpRequestCreate, TopUpRequestReview, PurchaseCreate


_ACTIVE_STATUSES = {"pending"}
_TERMINAL_STATUSES = {"approved", "rejected", "cancelled"}


def create_request(db: Session, page_id: uuid.UUID, data: TopUpRequestCreate) -> models.TopUpRequest:
    """Page-owner submits a new pending request. No purchase happens yet."""
    page_service.get_page_or_404(db, page_id)
    req = models.TopUpRequest(
        page_id=page_id,
        sku_type=data.sku_type,
        sku_ref_id=data.sku_ref_id,
        amount_paid_cents=data.amount_paid_cents,
        payment_method=data.payment_method,
        payment_ref=data.payment_ref,
        payment_note=data.payment_note,
        status="pending",
    )
    return top_up_request_repo.create(db, req)


def list_for_page(
    db: Session, page_id: uuid.UUID, offset: int, limit: int,
    status_filter: Optional[str] = None,
) -> Tuple[List[models.TopUpRequest], int]:
    page_service.get_page_or_404(db, page_id)
    return top_up_request_repo.list_for_page(db, page_id, offset, limit, status_filter)


def cancel_own(db: Session, page_id: uuid.UUID, req_id: uuid.UUID) -> models.TopUpRequest:
    """Page owner cancels their own pending request. Approved/rejected are locked."""
    req = _get_own_or_404(db, page_id, req_id)
    if req.status != "pending":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Cannot cancel request in '{req.status}' status")
    req.status = "cancelled"
    return top_up_request_repo.save(db, req)


def list_all(
    db: Session, offset: int, limit: int,
    status_filter: Optional[str] = None, page_id: Optional[uuid.UUID] = None,
) -> Tuple[List[models.TopUpRequest], int]:
    return top_up_request_repo.list_all(db, offset, limit, status_filter, page_id)


def approve(
    db: Session, req_id: uuid.UUID, admin: models.Admin, review: TopUpRequestReview,
) -> models.TopUpRequest:
    """Admin approval: run the standard purchase pipeline, then mark approved
    with a link to the created Purchase. Rejected by purchase_service (gate
    R5, tier catalog_max, etc.) surfaces as a 400 and leaves the request
    pending so the admin can reject with a note or ask the merchant to fix."""
    req = _get_pending_or_400(db, req_id)
    purchase = purchase_service.record_purchase(
        db, req.page_id,
        PurchaseCreate(
            sku_type=req.sku_type,
            sku_ref_id=req.sku_ref_id,
            amount_paid_cents=req.amount_paid_cents,
            payment_method=req.payment_method,
            payment_ref=req.payment_ref,
            payment_note=req.payment_note,
        ),
    )
    req.status = "approved"
    req.admin_note = review.admin_note
    req.reviewed_by_admin_id = admin.id
    req.reviewed_at = datetime.utcnow()
    req.created_purchase_id = purchase.id
    return top_up_request_repo.save(db, req)


def reject(
    db: Session, req_id: uuid.UUID, admin: models.Admin, review: TopUpRequestReview,
) -> models.TopUpRequest:
    """Admin rejection — pending → rejected with note. No purchase created."""
    req = _get_pending_or_400(db, req_id)
    req.status = "rejected"
    req.admin_note = review.admin_note
    req.reviewed_by_admin_id = admin.id
    req.reviewed_at = datetime.utcnow()
    return top_up_request_repo.save(db, req)


# ── internals ─────────────────────────────────────────────────────────────

def _get_own_or_404(db: Session, page_id: uuid.UUID, req_id: uuid.UUID) -> models.TopUpRequest:
    req = top_up_request_repo.get_by_id(db, req_id)
    if req is None or req.page_id != page_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Top-up request not found")
    return req


def _get_pending_or_400(db: Session, req_id: uuid.UUID) -> models.TopUpRequest:
    req = top_up_request_repo.get_by_id(db, req_id)
    if req is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Top-up request not found")
    if req.status != "pending":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Cannot review request in '{req.status}' status")
    return req
