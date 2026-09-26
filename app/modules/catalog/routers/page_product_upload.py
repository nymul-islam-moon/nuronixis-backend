"""Product upload workflow for page owners (page login).

Products go directly into the products table as review_status='pending'.
Status flow: pending → submitted → processing → live / rejected / failed

1. Page owner uploads one-by-one or via CSV (product lands as pending)
2. Page owner sends for review (pending → submitted)
3. Admin approves → enrichment runs (processing) → live
4. Admin rejects → rejected (page owner can fix and re-request)
5. Enrichment failure → failed (admin can retry; page owner can edit and resubmit)
"""
import uuid
import io
import csv
import logging
from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, BackgroundTasks
from sqlalchemy.orm import Session
from app.core.database import get_db, SessionLocal
from app.core.auth import get_current_page
from app import models
from app.modules.catalog.services import job_tracker_service
from app.modules.catalog.services.product_upload_validation import validate_product_upload
from app.core.api_response import ok
from pydantic import BaseModel
from typing import Optional
from decimal import Decimal
from app.constants import ReviewStatus

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/page/uploads", tags=["page-uploads"])


class ProductCreate(BaseModel):
    product_name: str
    post_link: str
    category: Optional[str] = None
    description: Optional[str] = None
    price: Optional[float] = None
    discount_price: Optional[float] = None
    stock: Optional[int] = None


class ProductUploadResponse(BaseModel):
    id: uuid.UUID
    page_id: uuid.UUID
    product_name: str
    category: Optional[str] = None
    description: Optional[str] = None
    price: Optional[float] = None
    discount_price: Optional[float] = None
    stock: Optional[int] = None
    post_link: str
    review_status: str
    rejection_reason: Optional[str] = None
    created_at: str
    updated_at: str

    model_config = {"from_attributes": True}

    def model_post_init(self, __context):
        if hasattr(self, "created_at") and not isinstance(self.created_at, str):
            object.__setattr__(self, "created_at", str(self.created_at))
        if hasattr(self, "updated_at") and not isinstance(self.updated_at, str):
            object.__setattr__(self, "updated_at", str(self.updated_at))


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
        "created_at": str(product.created_at),
        "updated_at": str(product.updated_at),
    }


def _count_occupied_slots(db: Session, page_id: uuid.UUID) -> int:
    """Count products that occupy a plan slot: pending + submitted + live + failed."""
    return (
        db.query(models.Product)
        .filter(
            models.Product.page_id == page_id,
            models.Product.review_status.in_([ReviewStatus.PENDING, ReviewStatus.SUBMITTED, ReviewStatus.LIVE, ReviewStatus.FAILED]),
        )
        .count()
    )


@router.post("")
def create_product(data: ProductCreate,
                   page: models.Page = Depends(get_current_page),
                   db: Session = Depends(get_db)):
    """Upload a product. Lands as review_status='pending'.

    Field lengths + total LLM-input-token budget are enforced here, at
    creation time — not just at submit-for-review — so an oversized product
    can never even land in the database (Phase 2, subscription cost fix:
    this was previously only checked at submit-for-review, so create/edit
    let unbounded text straight through).

    Plan slot cap is checked: pending + requested + live must be < product_slots_purchased.
    """
    is_valid, errors = validate_product_upload({
        "product_name": data.product_name,
        "post_link": data.post_link,
        "category": data.category,
        "description": data.description,
        "price": data.price,
        "discount_price": data.discount_price,
        "stock": data.stock,
    })
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Product has validation errors: {'; '.join(e.get('error','') for e in errors)}",
        )

    from app.modules.billing.services import page_account_service
    acc = page_account_service.get_for_page(db, page.id)
    if acc is None or acc.product_slots_purchased <= 0:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="No active subscription. Ask admin to attach a plan before uploading products.",
        )
    occupied = _count_occupied_slots(db, page.id)
    if occupied >= acc.product_slots_purchased:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Product slot cap reached: {acc.product_slots_purchased} slot(s) on your plan, "
                f"{occupied} already in use. Delete a product or ask admin to upgrade the plan."
            ),
        )

    product = models.Product(
        page_id=page.id,
        product_name=data.product_name,
        category=data.category,
        description=data.description,
        price=data.price,
        discount_price=data.discount_price,
        stock=data.stock,
        post_link=data.post_link,
        review_status=ReviewStatus.PENDING,
    )
    db.add(product)
    db.commit()
    db.refresh(product)
    return ok(_serialize(product), "Product saved. Send for review when ready.")


@router.patch("/{product_id}")
def edit_product(product_id: uuid.UUID, data: ProductCreate,
                 page: models.Page = Depends(get_current_page),
                 db: Session = Depends(get_db)):
    """Edit a pending or rejected product."""
    product = (
        db.query(models.Product)
        .filter(models.Product.id == product_id, models.Product.page_id == page.id)
        .first()
    )
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    if product.review_status not in (ReviewStatus.PENDING, ReviewStatus.REJECTED, ReviewStatus.FAILED):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot edit a product with status '{product.review_status}'. Only pending or rejected products can be edited.",
        )

    is_valid, errors = validate_product_upload({
        "product_name": data.product_name,
        "post_link": data.post_link,
        "category": data.category,
        "description": data.description,
        "price": data.price,
        "discount_price": data.discount_price,
        "stock": data.stock,
    })
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Product has validation errors: {'; '.join(e.get('error','') for e in errors)}",
        )

    product.product_name = data.product_name
    product.category = data.category
    product.description = data.description
    product.price = data.price
    product.discount_price = data.discount_price
    product.stock = data.stock
    product.post_link = data.post_link
    if product.review_status in (ReviewStatus.REJECTED, ReviewStatus.FAILED):
        product.review_status = ReviewStatus.PENDING
        product.rejection_reason = None
    db.commit()
    db.refresh(product)
    return ok(_serialize(product), "Product updated.")


@router.post("/{product_id}/submit-for-review")
def request_review(product_id: uuid.UUID,
                   page: models.Page = Depends(get_current_page),
                   db: Session = Depends(get_db)):
    """Send a product for admin review (pending → requested)."""
    product = (
        db.query(models.Product)
        .filter(models.Product.id == product_id, models.Product.page_id == page.id)
        .first()
    )
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    if product.review_status not in (ReviewStatus.PENDING,):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot request review from '{product.review_status}' status. Only pending products can be submitted.",
        )

    is_valid, errors = validate_product_upload({
        "product_name": product.product_name,
        "post_link": product.post_link,
        "category": product.category,
        "description": product.description,
        "price": float(product.price) if product.price else None,
        "stock": product.stock,
    })
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Product has validation errors: {'; '.join(e.get('error','') for e in errors)}",
        )

    from app.modules.billing.services import page_account_service
    acc = page_account_service.get_for_page(db, page.id)
    if acc is None or acc.product_slots_purchased <= 0:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="No active subscription. Ask admin to attach a plan first.",
        )
    occupied = _count_occupied_slots(db, page.id)
    if occupied > acc.product_slots_purchased:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Product slot cap reached: {acc.product_slots_purchased} slot(s) on your plan, "
                f"{occupied} already in use."
            ),
        )

    product.review_status = ReviewStatus.SUBMITTED
    db.commit()
    db.refresh(product)
    return ok(_serialize(product), "✅ Submitted for admin review.")


@router.post("/bulk-submit")
def bulk_request_review(payload: dict,
                        page: models.Page = Depends(get_current_page),
                        db: Session = Depends(get_db)):
    """Bulk send pending products for review.

    Request body: { "upload_ids": ["id1", "id2"] }
    """
    raw_ids = payload.get("upload_ids", [])
    if not raw_ids:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No product IDs provided")

    try:
        product_ids = [uuid.UUID(str(i)) for i in raw_ids]
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid product ID format")

    from app.modules.billing.services import page_account_service
    acc = page_account_service.get_for_page(db, page.id)
    if acc is None or acc.product_slots_purchased <= 0:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="No active subscription. Ask admin to attach a plan first.",
        )

    submitted = []
    skipped = []
    for pid in product_ids:
        product = (
            db.query(models.Product)
            .filter(models.Product.id == pid, models.Product.page_id == page.id)
            .first()
        )
        if not product:
            skipped.append({"id": str(pid), "reason": "not_found"})
            continue
        if product.review_status != ReviewStatus.PENDING:
            skipped.append({"id": str(pid), "reason": f"status_{product.review_status}"})
            continue
        product.review_status = ReviewStatus.SUBMITTED
        submitted.append(str(pid))

    db.commit()

    message = f"✅ {len(submitted)} product(s) submitted for review."
    if skipped:
        message += f" Skipped {len(skipped)} (wrong status or not found)."

    return ok(
        {"submitted_count": len(submitted), "skipped_count": len(skipped), "skipped": skipped},
        message,
    )


@router.get("")
def list_products(offset: int = 0, limit: int = 20,
                  page: models.Page = Depends(get_current_page),
                  db: Session = Depends(get_db)):
    """List all products for this page (all statuses)."""
    products = (
        db.query(models.Product)
        .filter(models.Product.page_id == page.id)
        .order_by(models.Product.created_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return ok([_serialize(p) for p in products], f"Found {len(products)} products.")


@router.get("/{product_id}")
def get_product(product_id: uuid.UUID,
                page: models.Page = Depends(get_current_page),
                db: Session = Depends(get_db)):
    """Get details of a product including review status and rejection reason."""
    product = (
        db.query(models.Product)
        .filter(models.Product.id == product_id, models.Product.page_id == page.id)
        .first()
    )
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    return ok(_serialize(product), "Product details retrieved.")


@router.delete("/{product_id}")
def delete_product(product_id: uuid.UUID,
                   page: models.Page = Depends(get_current_page),
                   db: Session = Depends(get_db)):
    """Delete a pending or rejected product. Live or requested products cannot be deleted here."""
    product = (
        db.query(models.Product)
        .filter(models.Product.id == product_id, models.Product.page_id == page.id)
        .first()
    )
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    if product.review_status not in (ReviewStatus.PENDING, ReviewStatus.SUBMITTED, ReviewStatus.REJECTED, ReviewStatus.FAILED):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot delete a product with status '{product.review_status}'. Products under processing or already live cannot be deleted here.",
        )

    db.delete(product)
    db.commit()
    return ok(None, "Product deleted.")


@router.post("/csv")
async def upload_products_csv(
    file: UploadFile = File(...),
    page: models.Page = Depends(get_current_page),
    db: Session = Depends(get_db),
):
    """Bulk upload products from CSV. Each row lands as pending.

    CSV columns: product_name, post_link, category, description, price, discount_price, stock.
    Plan slot cap is enforced: rows that would exceed the cap are skipped.
    """
    if not file.filename.endswith(".csv"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="File must be CSV format")

    from app.modules.billing.services import page_account_service
    acc = page_account_service.get_for_page(db, page.id)
    if acc is None or acc.product_slots_purchased <= 0:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="No active subscription. Ask admin to attach a plan before uploading products.",
        )
    occupied = _count_occupied_slots(db, page.id)
    available = acc.product_slots_purchased - occupied
    if available <= 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Product slot cap reached: {acc.product_slots_purchased} slot(s) on your plan, "
                f"{occupied} already in use."
            ),
        )

    try:
        content = await file.read()
        csv_reader = csv.DictReader(io.StringIO(content.decode("utf-8")))
        if not csv_reader.fieldnames:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="CSV file is empty")

        rows: list[dict] = []
        parse_errors: list[dict] = []
        for row_num, row in enumerate(csv_reader, start=2):
            try:
                rows.append({
                    "product_name": (row.get("product_name") or "").strip(),
                    "post_link": (row.get("post_link") or "").strip(),
                    "category": (row.get("category") or "").strip() or None,
                    "description": (row.get("description") or "").strip() or None,
                    "price": float(row.get("price", 0)) if (row.get("price") or "").strip() else None,
                    "discount_price": float(row.get("discount_price", 0)) if (row.get("discount_price") or "").strip() else None,
                    "stock": int(row.get("stock", 0)) if (row.get("stock") or "").strip() else None,
                    "_row_num": row_num,
                })
            except ValueError as e:
                parse_errors.append({"row": row_num, "message": f"Invalid data format: {e}"})

        if not rows:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"CSV had no importable rows. {len(parse_errors)} parse error(s).",
            )

        # Reject the whole file if it would exceed the slot cap.
        # Partial imports are confusing — the owner should know upfront that
        # their plan is too small rather than discovering only some rows landed.
        if len(rows) > available:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"CSV has {len(rows)} row(s) but only {available} slot(s) remaining "
                    f"({acc.product_slots_purchased} purchased, {occupied} in use). "
                    f"Remove some existing products first, or ask admin to upgrade your plan."
                ),
            )

        slot_ids = [f"csv-row-{r['_row_num']}" for r in rows]
        job = job_tracker_service.create_job(db, "csv_import", page.id, slot_ids)

        from app.integrations.arq_queue import get_arq_pool
        pool = await get_arq_pool()
        await pool.enqueue_job("import_csv_rows_task", str(job.id), str(page.id), rows)

        logger.info(
            f"[CSV IMPORT] Page {page.id} enqueued job {job.id} — "
            f"{len(rows)} rows, {len(parse_errors)} parse errors"
        )

        return ok(
            {
                "job_id": str(job.id),
                "total_rows": len(rows),
                "parse_errors": parse_errors,
            },
            f"📥 CSV queued — {len(rows)} row(s) importing in the background.",
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"CSV upload failed: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Failed to process CSV: {e}")
