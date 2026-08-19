"""Product upload workflow for page owners (page login).

Workflow:
1. Page owner creates/edits products (saved as draft)
2. System validates immediately
3. Page owner submits for review when ready
4. Admin reviews and approves OR rejects with feedback
5. If rejected: page owner fixes and resubmits
6. On approval: system enriches + embeds + inserts to DB + enables LLM
"""
import uuid
import io
import csv
import logging
from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, BackgroundTasks
from sqlalchemy.orm import Session
from app.core.database import get_db, SessionLocal
from app.core.auth import get_current_page
from app import models, schemas
from app.modules.catalog.repositories import product_upload_repo
from app.modules.catalog.services.product_upload_validation import validate_product_upload
from app.modules.catalog.services import job_tracker_service, product_service, product_upload_service
from app.core.api_response import ok

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/page/uploads", tags=["page-uploads"])


@router.post("")
def create_product_draft(data: schemas.ProductUploadCreate, page: models.Page = Depends(get_current_page),
                         db: Session = Depends(get_db)):
    """Create a product draft. Validates immediately but doesn't submit for review yet.

    Status: draft (page owner can edit or submit when ready)
    Sparse data is OK! LLM will enrich it after admin approves.
    """
    # Validate
    is_valid, errors = validate_product_upload(data.model_dump())

    # Store as draft (submission_status = "draft")
    upload = product_upload_repo.create(db, page.id, {
        **data.model_dump(),
        "is_valid": is_valid,
        "validation_errors": errors,
        "submission_status": "draft"  # Start as draft, not submitted
    })

    return ok(
        schemas.ProductUploadResponse.model_validate(upload),
        "Product saved as draft. Fix validation errors or submit for review when ready."
    )


@router.patch("/{upload_id}")
def edit_product_draft(upload_id: uuid.UUID, data: schemas.ProductUploadCreate,
                       page: models.Page = Depends(get_current_page),
                       db: Session = Depends(get_db)):
    """Edit a draft product. Re-validates immediately.

    Only allowed for draft products. Once submitted for review, editing is not allowed.
    """
    upload = product_upload_repo.get_by_id(db, upload_id)
    if not upload:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")
    if upload.page_id != page.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your upload")
    if upload.submission_status != "draft":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                          detail=f"Cannot edit product in '{upload.submission_status}' status. Only drafts can be edited.")

    # Re-validate
    is_valid, errors = validate_product_upload(data.model_dump())

    # Update the product
    for field, value in data.model_dump().items():
        setattr(upload, field, value)
    upload.is_valid = is_valid
    upload.validation_errors = errors
    db.commit()
    db.refresh(upload)

    return ok(
        schemas.ProductUploadResponse.model_validate(upload),
        "Product updated. Submit for review when all validation errors are fixed."
    )


@router.post("/{upload_id}/submit-for-review")
def submit_for_review(upload_id: uuid.UUID, page: models.Page = Depends(get_current_page),
                      db: Session = Depends(get_db)):
    """Submit a product for admin review. Works for draft or rejected products.

    Workflow:
    - Draft: Fix validation errors, then submit
    - Rejected: Fix per admin's rejection_reason, then resubmit

    Requires: is_valid=true (no validation errors)
    Status changes: draft/rejected → submitted_for_review → under_review (when admin opens)
    """
    upload = product_upload_repo.get_by_id(db, upload_id)
    if not upload:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")
    if upload.page_id != page.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your upload")

    # Allow submission from draft or rejected status only
    if upload.submission_status not in ["draft", "rejected"]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                          detail=f"Cannot submit from '{upload.submission_status}' status. Must be draft or rejected.")

    if not upload.is_valid:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                          detail="Cannot submit: product has validation errors. Fix them first.")

    # S6 slot-cap soft gate — reject the submit up front when live-slots +
    # in-flight submissions already meet or exceed the plan cap. Prevents the
    # runaway "queue 200 uploads on a 20-slot plan" scenario.
    from app.modules.billing.services import page_account_service
    from app.modules.catalog.repositories import product_repo
    acc = page_account_service.get_for_page(db, page.id)
    if acc is None or acc.product_slots_purchased <= 0:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="No active subscription. Ask admin to attach a BundlePack before submitting products.",
        )
    live_count = len(product_repo.list_product_names_for_page(db, page.id))
    inflight_count = product_upload_repo.count_inflight_for_page(db, page.id, exclude_upload_id=upload_id)
    would_use = live_count + inflight_count + 1
    if would_use > acc.product_slots_purchased:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Product slot cap reached: {acc.product_slots_purchased} slot(s) purchased, "
                f"{live_count} live, {inflight_count} in review. Delete a live product or "
                "ask admin to upgrade the plan before submitting more."
            ),
        )

    # Mark as submitted for review
    upload.submission_status = "submitted_for_review"
    upload.rejection_reason = None  # Clear rejection reason if resubmitting
    db.commit()
    db.refresh(upload)

    return ok(
        schemas.ProductUploadResponse.model_validate(upload),
        "✅ Submitted for admin review. You'll be notified of the result soon."
    )


def _bulk_submit_background(job_id: uuid.UUID, upload_ids: list, page_id: uuid.UUID):
    """Background job: submit multiple products for review without blocking the request."""
    db = SessionLocal()
    logger.info(f"[BULK SUBMIT] Job {job_id} started with {len(upload_ids)} uploads for page {page_id}")

    try:
        job_tracker_service.mark_job_processing(db, job_id)

        for upload_id in upload_ids:
            try:
                logger.info(f"[BULK SUBMIT] Processing upload {upload_id}")
                upload = product_upload_repo.get_by_id(db, upload_id)

                if not upload or upload.page_id != page_id:
                    error_msg = "Upload not found or invalid"
                    logger.warning(f"[BULK SUBMIT] {upload_id}: {error_msg}")
                    job_tracker_service.update_item_status(
                        db, job_id, str(upload_id), "failed", error_msg
                    )
                    continue

                if upload.submission_status not in ["draft", "rejected"]:
                    error_msg = f"Cannot submit from {upload.submission_status} status"
                    logger.warning(f"[BULK SUBMIT] {upload_id}: {error_msg}")
                    job_tracker_service.update_item_status(
                        db, job_id, str(upload_id), "failed", error_msg
                    )
                    continue

                if not upload.is_valid:
                    error_msg = "Product has validation errors"
                    logger.warning(f"[BULK SUBMIT] {upload_id}: {error_msg}")
                    job_tracker_service.update_item_status(
                        db, job_id, str(upload_id), "failed", error_msg
                    )
                    continue

                logger.info(f"[BULK SUBMIT] Submitting {upload_id}: {upload.product_name}")
                job_tracker_service.update_item_status(db, job_id, str(upload_id), "processing", "Submitting...")

                upload.submission_status = "submitted_for_review"
                upload.rejection_reason = None
                db.commit()

                job_tracker_service.update_item_status(
                    db, job_id, str(upload_id), "completed", "Submitted for admin review"
                )
                logger.info(f"[BULK SUBMIT] Successfully submitted {upload_id}")
            except Exception as e:
                error_msg = f"{type(e).__name__}: {str(e)}"
                logger.error(f"[BULK SUBMIT ERROR] Failed to submit {upload_id}: {error_msg}", exc_info=True)
                job_tracker_service.update_item_status(
                    db, job_id, str(upload_id), "failed", error_msg
                )

        job_tracker_service.mark_job_completed(db, job_id)
        logger.info(f"[BULK SUBMIT DONE] Job {job_id} completed successfully")
    except Exception as e:
        error_msg = f"{type(e).__name__}: {str(e)}"
        logger.error(f"[BULK SUBMIT FATAL] Job {job_id} failed: {error_msg}", exc_info=True)
        job_tracker_service.mark_job_failed(db, job_id, error_msg)
    finally:
        db.close()


@router.post("/bulk-submit")
def bulk_submit_for_review(payload: dict, background_tasks: BackgroundTasks,
                          page: models.Page = Depends(get_current_page),
                          db: Session = Depends(get_db)):
    """Bulk submit multiple products for review WITHOUT blocking the request.

    The submission happens in the background, allowing the user to continue working.
    Returns immediately with job tracking ID for SSE updates.

    Request body: { "upload_ids": ["id1", "id2", "id3"] }
    """
    upload_ids = payload.get("upload_ids", [])
    if not upload_ids:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No upload IDs provided")

    # Convert string IDs to UUIDs
    try:
        upload_ids = [uuid.UUID(id) for id in upload_ids]
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid upload ID format")

    # Quick validation: check if uploads exist and belong to this page
    uploads = [product_upload_repo.get_by_id(db, uid) for uid in upload_ids]
    invalid_count = sum(1 for u in uploads if not u or u.page_id != page.id)
    if invalid_count > 0:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                          detail=f"{invalid_count} uploads not found or don't belong to your page")

    # S6 slot-cap soft gate — truncate the batch to what fits under the plan
    # cap instead of rejecting the whole submission. Drafts stay as drafts and
    # can be submitted later once slots free up.
    from app.modules.billing.services import page_account_service
    from app.modules.catalog.repositories import product_repo
    acc = page_account_service.get_for_page(db, page.id)
    if acc is None or acc.product_slots_purchased <= 0:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="No active subscription. Ask admin to attach a BundlePack before submitting products.",
        )
    live_count = len(product_repo.list_product_names_for_page(db, page.id))
    already_inflight = product_upload_repo.count_inflight_for_page(db, page.id)
    available_slots = acc.product_slots_purchased - live_count - already_inflight
    if available_slots <= 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Product slot cap reached: {acc.product_slots_purchased} slot(s) purchased, "
                f"{live_count} live, {already_inflight} in review. Delete a live product or "
                "ask admin to upgrade the plan before submitting more."
            ),
        )

    skipped_count = max(0, len(upload_ids) - available_slots)
    if skipped_count > 0:
        upload_ids = upload_ids[:available_slots]

    # Create job tracker
    job = job_tracker_service.create_job(db, "page_submit", page.id, upload_ids)

    # Start background job
    background_tasks.add_task(_bulk_submit_background, job.id, upload_ids, page.id)

    logger.info(f"[BULK SUBMIT STARTED] Page {page.id} starting job {job.id} with {len(upload_ids)} products "
                f"(skipped {skipped_count} over cap)")

    message = f"✅ Bulk submission started for {len(upload_ids)} product(s)."
    if skipped_count > 0:
        message = (
            f"✅ Submitted {len(upload_ids)} of {len(upload_ids) + skipped_count} product(s). "
            f"Skipped {skipped_count} — plan cap is {acc.product_slots_purchased} slot(s). "
            "Remaining drafts stay in your list; submit them later once slots free up."
        )

    return ok(
        {
            "job_id": str(job.id),
            "submitted_count": len(upload_ids),
            "skipped_count": skipped_count,
            "available_slots": available_slots,
        },
        message,
    )


@router.post("/estimate-cost")
def estimate_upload_cost(payload: dict, page: models.Page = Depends(get_current_page),
                         db: Session = Depends(get_db)):
    """S7.M4 — Gate G4: return per-item + aggregate cost estimate for a
    batch of uploads the page owner is about to submit. Body:
    `{ "upload_ids": ["…"] }`. Items outside the page or in a non-
    submittable status are surfaced in `skipped` with a reason string."""
    raw_ids = payload.get("upload_ids") or []
    if not isinstance(raw_ids, list) or not raw_ids:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="upload_ids must be a non-empty list")
    try:
        upload_ids = [uuid.UUID(str(x)) for x in raw_ids]
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Invalid upload ID format")
    result = product_upload_service.estimate_upload_cost(db, page.id, upload_ids)
    return ok(result, f"Estimated cost for {result['counts']['eligible']} upload(s).")


@router.get("/check-duplicate")
def check_duplicate(name: str, exclude_upload_id: uuid.UUID | None = None,
                    page: models.Page = Depends(get_current_page),
                    db: Session = Depends(get_db)):
    """S7.M2 — before creating a new draft, ask if a product with this name
    already exists on the page (as a live Product or an active upload).
    Returns the matching record so the UI can offer a merge prompt.

    `exclude_upload_id` lets the edit-draft path check for name collisions
    without matching itself.
    """
    match = product_service.find_duplicate_for_page(
        db, page.id, name, exclude_upload_id=exclude_upload_id
    )
    if match is None:
        return ok({"duplicate": None}, "No duplicate found.")

    rec = match["record"]
    if match["match_type"] == "live_product":
        payload = {
            "match_type": "live_product",
            "id": str(rec.id),
            "product_name": rec.product_name,
            "category": rec.category,
            "description": rec.description,
            "price": float(rec.price) if rec.price is not None else None,
            "discount_price": float(rec.discount_price) if rec.discount_price is not None else None,
            "stock": rec.stock,
            "post_link": rec.post_link,
        }
    else:
        payload = {
            "match_type": "upload",
            "id": str(rec.id),
            "product_name": rec.product_name,
            "category": rec.category,
            "description": rec.description,
            "price": float(rec.price) if rec.price is not None else None,
            "discount_price": float(rec.discount_price) if rec.discount_price is not None else None,
            "stock": rec.stock,
            "post_link": rec.post_link,
            "submission_status": rec.submission_status,
        }
    return ok({"duplicate": payload}, "Duplicate product found on this page.")


@router.get("")
def list_uploads(offset: int = 0, limit: int = 20, page: models.Page = Depends(get_current_page),
                 db: Session = Depends(get_db)):
    """List all your product uploads with their current status.

    Statuses: draft, submitted_for_review, under_review, approved, rejected, enriching, live
    """
    uploads = product_upload_repo.get_by_page_id(db, page.id, offset, limit)
    return ok(
        [schemas.ProductUploadResponse.model_validate(u) for u in uploads],
        f"Found {len(uploads)} uploads."
    )


@router.get("/{upload_id}")
def get_upload(upload_id: uuid.UUID, page: models.Page = Depends(get_current_page),
               db: Session = Depends(get_db)):
    """Get details of a product including validation errors or rejection reason.

    If rejected: shows rejection_reason (reason why admin rejected)
    If draft: shows validation_errors (if any)
    """
    upload = product_upload_repo.get_by_id(db, upload_id)
    if not upload:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")
    if upload.page_id != page.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your upload")

    return ok(
        schemas.ProductUploadResponse.model_validate(upload),
        "Upload details retrieved."
    )


@router.delete("/{upload_id}")
def delete_upload(upload_id: uuid.UUID, page: models.Page = Depends(get_current_page),
                  db: Session = Depends(get_db)):
    """Delete/archive an upload. Only allowed for draft or rejected products.

    Cannot delete: submitted_for_review, under_review, approved, enriching, live
    """
    upload = product_upload_repo.get_by_id(db, upload_id)
    if not upload:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found")
    if upload.page_id != page.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your upload")

    # Allow deletion of draft, rejected, and processing_failed products
    if upload.submission_status not in ["draft", "rejected", "processing_failed"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot delete product in '{upload.submission_status}' status."
        )

    product_upload_repo.delete(db, upload_id)
    return ok(None, "Upload deleted.")


@router.post("/csv")
async def upload_products_csv(
    file: UploadFile = File(...),
    page: models.Page = Depends(get_current_page),
    db: Session = Depends(get_db)
):
    """S7.M5 — bulk upload products from CSV via the async queue.

    Router parses the CSV header + rows (fast, keeps the request light)
    and enqueues an ARQ job that creates each draft ProductUpload in the
    worker. Returns `{job_id, total_rows}` immediately so the frontend can
    subscribe to the existing SSE progress stream.

    CSV columns (header row): product_name, post_link, category, description, price, discount_price, stock.
    All rows land as drafts — reaching LIVE still requires submit-for-review + admin approval.
    """
    if not file.filename.endswith('.csv'):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="File must be CSV format")

    try:
        content = await file.read()
        csv_reader = csv.DictReader(io.StringIO(content.decode('utf-8')))
        if not csv_reader.fieldnames:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="CSV file is empty")

        # Pre-parse rows so the ARQ payload is a serialisable list of dicts.
        # 500 rows ≈ ~100 KB — well within Redis payload limits and much
        # cheaper than shipping the raw file over the queue.
        rows: list[dict] = []
        parse_errors: list[dict] = []
        for row_num, row in enumerate(csv_reader, start=2):  # header is row 1
            try:
                product_data = {
                    "product_name": (row.get("product_name") or "").strip(),
                    "post_link": (row.get("post_link") or "").strip(),
                    "category": (row.get("category") or "").strip() or None,
                    "description": (row.get("description") or "").strip() or None,
                    "price": float(row.get("price", 0)) if (row.get("price") or "").strip() else None,
                    "discount_price": float(row.get("discount_price", 0)) if (row.get("discount_price") or "").strip() else None,
                    "stock": int(row.get("stock", 0)) if (row.get("stock") or "").strip() else None,
                    "_row_num": row_num,
                }
                rows.append(product_data)
            except ValueError as e:
                parse_errors.append({"row": row_num, "message": f"Invalid data format: {e}"})

        if not rows:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"CSV had no importable rows. {len(parse_errors)} parse error(s).",
            )

        # Seed the JobTracker with a synthetic upload_id per row so the
        # worker can update progress slot-by-slot and the existing SSE
        # stream renders row-by-row status without any router changes.
        slot_ids = [f"csv-row-{r['_row_num']}" for r in rows]
        job = job_tracker_service.create_job(db, "csv_import", page.id, slot_ids)

        # Enqueue via the S7.M1 pool; worker registers in worker_settings.
        from app.integrations.arq_queue import get_arq_pool
        pool = await get_arq_pool()
        await pool.enqueue_job(
            "import_csv_rows_task",
            str(job.id),
            str(page.id),
            rows,
        )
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
            f"📥 CSV queued — {len(rows)} row(s) importing in the background. "
            f"Track via /api/page/jobs/{job.id}/stream.",
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"CSV upload failed: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Failed to process CSV: {e}")
