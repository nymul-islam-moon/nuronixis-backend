"""Page owner endpoint to view their products (WITHOUT costs).

Page operators can see their products but NOT the enrichment costs.
"""
import uuid
import logging
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.auth import get_current_page
from app import models
from app.core.api_response import ok
from app.modules.catalog.services import product_service
from app import schemas
from pydantic import BaseModel
from typing import Optional
from decimal import Decimal

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/page/products", tags=["page-products"])


class ProductResponse(BaseModel):
    """Product details (page owner view - NO costs)."""
    id: uuid.UUID
    page_id: uuid.UUID
    product_name: str
    category: Optional[str]
    price: Optional[Decimal]
    discount_price: Optional[Decimal]
    stock: Optional[int]
    description: Optional[str]
    post_link: str
    review_status: str
    rejection_reason: Optional[str] = None
    enriched_metadata: Optional[dict]
    created_at: str

    model_config = {"from_attributes": True}


@router.get("")
def list_my_products(offset: int = 0, limit: int = 20,
                     page: models.Page = Depends(get_current_page),
                     db: Session = Depends(get_db)):
    """Page operator views their own products (costs are hidden)."""
    products = product_service.list_page_products(
        db, page.id, offset=offset, limit=limit, only_ok=True
    )

    return ok(
        [ProductResponse.model_validate(p) for p in products],
        f"Found {len(products)} products."
    )


@router.get("/{product_id}")
def get_product(product_id: uuid.UUID, page: models.Page = Depends(get_current_page),
                db: Session = Depends(get_db)):
    """Page operator views product details (costs hidden)."""
    product = product_service.get_page_product(db, product_id, page.id)

    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    return ok(ProductResponse.model_validate(product), "Product retrieved.")


@router.post("/{product_id}/merge")
def merge_into_product(product_id: uuid.UUID, data: schemas.ProductUploadCreate,
                       page: models.Page = Depends(get_current_page),
                       db: Session = Depends(get_db)):
    """S7.M2 — overlay new upload data onto an existing live product.

    Called from the frontend duplicate-merge dialog when the page owner
    chooses to update the existing product instead of creating a new draft.
    product_name is preserved (it's the match key); other non-null fields
    are overwritten. Enrichment / embeddings are NOT re-run — stale
    embeddings when description or category change are a known follow-up.
    """
    product = product_service.get_page_product(db, product_id, page.id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    updated = product_service.merge_upload_data_into_product(db, product, data.model_dump())
    logger.info(f"[MERGE PRODUCT] Page {page.id} merged new data into product {product_id}")
    return ok(
        ProductResponse.model_validate(updated),
        f"✅ Merged into existing product '{updated.product_name}'."
    )


@router.delete("/{product_id}")
def delete_product(product_id: uuid.UUID,
                   page: models.Page = Depends(get_current_page),
                   db: Session = Depends(get_db)):
    """Delete a live product."""
    product = product_service.get_page_product(db, product_id, page.id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    if product.review_status not in ("live", "pending", "rejected"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot delete product in '{product.review_status}' status.",
        )

    name = product.product_name
    db.delete(product)
    db.commit()
    logger.info(f"[DELETE PRODUCT] Deleted '{name}' (product_id={product_id})")
    return ok(None, f"'{name}' deleted.")
