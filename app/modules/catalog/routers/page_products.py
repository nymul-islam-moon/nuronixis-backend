"""Page owner endpoint to view their products (WITHOUT costs).

Page operators can see their products but NOT the enrichment costs.
"""
import uuid
import logging
from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.auth import get_current_page
from app import models
from app.core.api_response import ok
from app.modules.catalog.repositories import product_repo
from app.modules.catalog.services import job_tracker_service, product_service
from app import schemas
from pydantic import BaseModel, model_validator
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
    normalization_status: Optional[str]
    status: str = "live"
    enriched_metadata: Optional[dict]
    created_at: str

    model_config = {"from_attributes": True}

    @model_validator(mode="after")
    def compute_status(self) -> "ProductResponse":
        mapping = {"ok": "live", "partial": "enriching", "failed": "rejected"}
        self.status = mapping.get(self.normalization_status or "", "draft")
        return self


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


def _delete_product_background(job_id: uuid.UUID, product_id: uuid.UUID, page_id: uuid.UUID):
    """Background job: delete product and its linked ProductUpload record."""
    from app.core.database import SessionLocal
    db = SessionLocal()
    try:
        job_tracker_service.mark_job_processing(db, job_id)
        logger.info(f"[DELETE PRODUCT] Starting deletion of product {product_id} for page {page_id}")

        name = product_repo.delete_with_upload_cleanup(db, product_id, page_id)
        if name is None:
            job_tracker_service.mark_job_failed(db, job_id, "Product not found or already deleted")
            logger.warning(f"[DELETE PRODUCT] Product {product_id} not found")
            return

        # S6 slot-cap accounting — free the slot on successful delete.
        from app.modules.billing.services import page_account_service as _acc_svc
        _acc_svc.release_product_slot(db, page_id, 1)

        job_tracker_service.update_item_status(db, job_id, str(product_id), "completed", f"Deleted: {name}")
        job_tracker_service.mark_job_completed(db, job_id)
        logger.info(f"[DELETE PRODUCT] Deleted '{name}' (product_id={product_id})")
    except Exception as e:
        logger.error(f"[DELETE PRODUCT] Failed for product {product_id}: {e}")
        try:
            job_tracker_service.mark_job_failed(db, job_id, str(e))
        except Exception:
            pass
    finally:
        db.close()


@router.delete("/{product_id}")
def delete_product(product_id: uuid.UUID,
                   background_tasks: BackgroundTasks,
                   page: models.Page = Depends(get_current_page),
                   db: Session = Depends(get_db)):
    """Delete a live product. Runs as a background job and cleans up the linked upload record."""
    product = product_service.get_page_product(db, product_id, page.id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    job = job_tracker_service.create_job(db, "page_delete_product", page.id, [product_id])
    background_tasks.add_task(_delete_product_background, job.id, product_id, page.id)
    logger.info(f"[DELETE PRODUCT] Queued deletion job {job.id} for product {product_id}")

    return ok({"job_id": str(job.id)}, f"Deletion of '{product.product_name}' queued.")
