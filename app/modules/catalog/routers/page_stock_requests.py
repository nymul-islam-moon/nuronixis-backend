"""Page-owner endpoints for the Stock Requests dashboard.

- GET  /api/page/stock-requests?status=pending|all   → list rows
- DELETE /api/page/stock-requests/{id}                → manual delete
"""
import uuid
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.core.database import get_db
from app.core.auth import get_current_page
from app.core.api_response import ok
from app.modules.catalog.repositories import stock_request_repo


router = APIRouter(prefix="/api/page/stock-requests", tags=["page-stock-requests"])


def _serialize(row: models.StockRequest, product: models.Product | None) -> dict:
    psids = list(row.waiting_psids or [])
    return {
        "id": str(row.id),
        "product_id": str(row.product_id),
        "product_name": product.product_name if product else None,
        "availability_state": (
            getattr(product, "availability_state", None) if product else None
        ),
        "waiting_count": len(psids),
        "waiting_psids": psids,
        "status": row.status,
        "first_asked_at": row.first_asked_at.isoformat() if row.first_asked_at else None,
        "last_asked_at": row.last_asked_at.isoformat() if row.last_asked_at else None,
        "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
    }


@router.get("")
def list_requests(
    status: str = "pending",
    page: models.Page = Depends(get_current_page),
    db: Session = Depends(get_db),
):
    if status == "pending":
        rows = stock_request_repo.list_pending_for_page(db, page.id)
    else:
        rows = stock_request_repo.list_all_for_page(db, page.id)
    products = {
        p.id: p
        for p in db.query(models.Product).filter(
            models.Product.id.in_([r.product_id for r in rows])
        )
    }
    payload = [_serialize(r, products.get(r.product_id)) for r in rows]
    return ok(payload, f"Found {len(payload)} stock requests.")


@router.delete("/{request_id}")
def delete_request(
    request_id: uuid.UUID,
    page: models.Page = Depends(get_current_page),
    db: Session = Depends(get_db),
):
    row = (
        db.query(models.StockRequest)
        .filter(
            models.StockRequest.id == request_id,
            models.StockRequest.page_id == page.id,
        )
        .one_or_none()
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    stock_request_repo.delete(db, row)
    return ok(None, "Stock request deleted.")
