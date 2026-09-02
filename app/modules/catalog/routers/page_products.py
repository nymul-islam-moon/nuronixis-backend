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
from app.constants import ReviewStatus

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/page/products", tags=["page-products"])


def _serialize(product: models.Product) -> dict:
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
    return ok([_serialize(p) for p in products], f"Found {len(products)} products.")


@router.get("/{product_id}")
def get_product(product_id: uuid.UUID, page: models.Page = Depends(get_current_page),
                db: Session = Depends(get_db)):
    """Page operator views product details (costs hidden)."""
    product = product_service.get_page_product(db, product_id, page.id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    return ok(_serialize(product), "Product retrieved.")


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


@router.delete("/{product_id}")
def delete_product(product_id: uuid.UUID,
                   page: models.Page = Depends(get_current_page),
                   db: Session = Depends(get_db)):
    """Delete a live product."""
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
