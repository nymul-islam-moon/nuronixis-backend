"""Page owner endpoint to view their products (WITHOUT costs).

Page operators can see their products but NOT the enrichment costs.
"""
import uuid
import logging
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from typing import Optional
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.auth import get_current_page
from app import models
from app.core.api_response import ok
from app.modules.catalog.services import product_service, stock_service
from app.modules.catalog.repositories import product_repo
from app.modules.billing.services import page_account_service
from app import schemas
from app.constants import ReviewStatus


_VALID_AVAILABILITY = {"in_stock", "out_of_stock", "discontinued"}


class ProductAvailabilityUpdate(BaseModel):
    availability_state: str


class ProductWeightUpdate(BaseModel):
    weight_grams: Optional[int] = None

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/page/products", tags=["page-products"])


def _serialize(product: models.Product, *, pending_qty: int = 0, next_refill_qty: Optional[int] = None) -> dict:
    return {
        "id": str(product.id),
        "page_id": str(product.page_id),
        "product_name": product.product_name,
        "category": product.category,
        "description": product.description,
        "price": float(product.price) if product.price is not None else None,
        "discount_price": float(product.discount_price) if product.discount_price is not None else None,
        "stock": product.stock,
        "post_link": product.post_link,
        "review_status": product.review_status,
        "rejection_reason": product.rejection_reason,
        "enriched_metadata": product.enriched_metadata,
        "availability_state": getattr(product, "availability_state", "in_stock") or "in_stock",
        "weight_grams": product.weight_grams,
        "pending_order_qty": pending_qty,
        "next_refill_qty": next_refill_qty,
        "created_at": str(product.created_at),
    }


@router.get("")
def list_my_products(offset: int = 0, limit: int = 20,
                     page: models.Page = Depends(get_current_page),
                     db: Session = Depends(get_db)):
    """Page operator views their own products (costs are hidden)."""
    products = product_service.list_page_products(
        db, page.id, offset=offset, limit=limit, only_ok=False
    )
    pending_map = product_repo.pending_quantity_map(db, page.id)
    rows = []
    for p in products:
        pending = int(pending_map.get(p.id, 0))
        nxt_qty = None
        if pending > 0:
            nxt = product_repo.next_preorder_line(db, p.id)
            nxt_qty = int(nxt.quantity) if nxt else None
        rows.append(_serialize(p, pending_qty=pending, next_refill_qty=nxt_qty))
    return ok(rows, f"Found {len(products)} products.")


@router.get("/{product_id}")
def get_product(product_id: uuid.UUID, page: models.Page = Depends(get_current_page),
                db: Session = Depends(get_db)):
    """Page operator views product details (costs hidden)."""
    product = product_service.get_page_product(db, product_id, page.id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    pending = int(product_repo.pending_quantity_map(db, page.id).get(product.id, 0))
    nxt_qty = None
    if pending > 0:
        nxt = product_repo.next_preorder_line(db, product.id)
        nxt_qty = int(nxt.quantity) if nxt else None
    return ok(_serialize(product, pending_qty=pending, next_refill_qty=nxt_qty), "Product retrieved.")


@router.post("/{product_id}/merge")
def merge_into_product(product_id: uuid.UUID, data: schemas.ProductUploadCreate,
                       page: models.Page = Depends(get_current_page),
                       db: Session = Depends(get_db)):
    """S7.M2 — overlay new upload data onto an existing live product.

    Called from the frontend duplicate-merge dialog when the page owner
    chooses to update the existing product instead of creating a new draft.
    product_name is preserved (it's the match key); other non-null fields
    are overwritten. Enrichment / embeddings are NOT re-run — stale
    embeddings when description or category change are a known leave-behind.
    """
    product = product_service.get_page_product(db, product_id, page.id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    updated = product_service.merge_upload_data_into_product(db, product, data.model_dump())
    logger.info(f"[MERGE PRODUCT] Page {page.id} merged new data into product {product_id}")
    return ok(_serialize(updated), f"✅ Merged into existing product '{updated.product_name}'.")


@router.patch("/{product_id}/availability")
def update_availability(product_id: uuid.UUID,
                        data: ProductAvailabilityUpdate,
                        page: models.Page = Depends(get_current_page),
                        db: Session = Depends(get_db)):
    """Set availability_state (in_stock / out_of_stock / discontinued).
    Flipping to in_stock or discontinued notifies every customer in the
    product's stock-request row and resolves the row."""
    if data.availability_state not in _VALID_AVAILABILITY:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"availability_state must be one of {_VALID_AVAILABILITY}")
    product = product_service.get_page_product(db, product_id, page.id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    old_state = product.availability_state or "in_stock"
    product.availability_state = data.availability_state
    db.commit()
    db.refresh(product)
    notified = 0
    if old_state != data.availability_state and data.availability_state in ("in_stock", "discontinued"):
        notified = stock_service.resolve_and_notify(db, page, product, data.availability_state)
    return ok({"product": _serialize(product), "notified_customers": notified},
              f"Availability set to '{data.availability_state}'.")


@router.patch("/{product_id}/weight")
def update_weight(product_id: uuid.UUID,
                  data: ProductWeightUpdate,
                  page: models.Page = Depends(get_current_page),
                  db: Session = Depends(get_db)):
    """Set weight_grams (accepts null to clear)."""
    if data.weight_grams is not None and data.weight_grams <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="weight_grams must be > 0")
    product = product_service.get_page_product(db, product_id, page.id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    product.weight_grams = data.weight_grams
    db.commit()
    db.refresh(product)
    return ok(_serialize(product), "Weight updated.")


@router.delete("/{product_id}")
def delete_product(product_id: uuid.UUID,
                   page: models.Page = Depends(get_current_page),
                   db: Session = Depends(get_db)):
    """Hard-delete a product. Gated by the admin-controlled delete_button_enabled
    flag on the page account."""
    page_account_service.assert_delete_allowed(db, page.id)
    product = product_service.get_page_product(db, product_id, page.id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    if product.review_status not in (ReviewStatus.LIVE, ReviewStatus.PENDING, ReviewStatus.REJECTED, ReviewStatus.FAILED):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot delete product in '{product.review_status}' status.",
        )

    name = product.product_name
    db.delete(product)
    db.commit()
    logger.info(f"[DELETE PRODUCT] Deleted '{name}' (product_id={product_id})")
    return ok(None, f"'{name}' deleted.")
