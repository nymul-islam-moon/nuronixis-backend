"""Admin product review workflow.

Products arrive in review_status='submitted'. Admin approves → enrichment runs → live.
Admin rejects → page owner sees rejection_reason and can fix+resubmit.
"""
import uuid
import logging
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.auth import get_current_admin
from app import models
from app.core.api_response import ok
from app.modules.catalog.repositories import product_repo
from app.modules.catalog.services import enrichment_reaper, job_tracker_service, review_notices
from app.modules.catalog.services.search import search_cache
from app.integrations.arq_queue import get_arq_pool
from app.constants import ReviewStatus

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin/product-uploads", tags=["admin-uploads"])


def _serialize(product: models.Product) -> dict:
    return {
        "id": str(product.id),
        "page_id": str(product.page_id),
        "product_name": product.product_name,
        "base_name": product.base_name or product.product_name,
        "group_key": product.group_key,
        "variant_attrs": product.variant_attrs or {},
        "category": product.category,
        "description": product.description,
        "price": float(product.price) if product.price is not None else None,
        "discount_price": float(product.discount_price) if product.discount_price is not None else None,
        "stock": product.stock,
        "post_link": product.post_link,
        "review_status": product.review_status,
        "rejection_reason": product.rejection_reason,
        "normalization_status": product.normalization_status,
        "created_at": str(product.created_at),
        "updated_at": str(product.updated_at),
    }


@router.get("/pending")
def list_pending_submissions(offset: int = 0, limit: int = 20,
                             admin: models.Admin = Depends(get_current_admin),
                             db: Session = Depends(get_db)):
    """List products awaiting admin review (review_status='requested')."""
    products = product_repo.list_submitted_page(db, offset, limit)
    return ok(
        [_serialize(p) for p in products],
        f"Found {len(products)} submissions pending review.",
    )


@router.get("/pending-groups")
def list_pending_groups(offset: int = 0, limit: int = 20,
                        admin: models.Admin = Depends(get_current_admin),
                        db: Session = Depends(get_db)):
    """Products awaiting review, one entry per product with its variants and short code."""
    from app.modules.catalog.services import variant_service
    groups = variant_service.review_groups(db)
    page = groups[offset:offset + limit]
    return ok(
        [{"page_id": str(g["page_id"]), "group_key": g["group_key"], "base_name": g["base_name"],
          "code": g["code"], "variant_count": len(g["items"]),
          "items": [_serialize(p) for p in g["items"]]} for g in page],
        f"Found {len(groups)} products pending review.",
    )


class GroupRef(BaseModel):
    page_id: uuid.UUID
    group_key: str


class GroupReject(GroupRef):
    rejection_reason: str = ""


def _group_rows(db: Session, ref: GroupRef) -> list[models.Product]:
    from app.modules.catalog.services import variant_service
    rows = variant_service.submitted_variants(db, ref.page_id, ref.group_key)
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="No variants of this product are awaiting review.")
    return rows


@router.post("/groups/approve")
async def approve_group(ref: GroupRef,
                        admin: models.Admin = Depends(get_current_admin),
                        db: Session = Depends(get_db)):
    """Approve every variant of one product that is awaiting review, in a single job."""
    rows = _group_rows(db, ref)
    ids = [p.id for p in rows]
    for p in rows:
        p.review_status = ReviewStatus.PROCESSING
    job = job_tracker_service.create_job(db, "admin_approve", ref.page_id, ids, admin.id,
                                         groups={str(p.id): ref.group_key for p in rows})
    db.commit()
    enrichment_reaper.mark_started()              # the hourly Maintenance checks it after the time limit

    pool = await get_arq_pool()
    await pool.enqueue_job("enrich_bulk_task", [str(i) for i in ids], str(job.id), str(admin.id))
    logger.info(f"[GROUP APPROVE] enqueued enrich_bulk_task job={job.id} variants={len(ids)}")
    search_cache.invalidate_page(str(ref.page_id))
    review_notices.refresh(db, ref.page_id)
    review_notices.tell_owner(db, ref.page_id, approved=True, names=review_notices.product_names(rows), variants=len(rows))
    return ok({"job_id": str(job.id), "approved_count": len(ids)},
              f"✅ Approval queued for {len(ids)} variant(s). Track progress at /api/admin/jobs/{job.id}/stream")


@router.post("/groups/reject")
def reject_group(ref: GroupReject,
                 admin: models.Admin = Depends(get_current_admin),
                 db: Session = Depends(get_db)):
    """Reject every variant of one product that is awaiting review. The owner can fix and resubmit."""
    reason = (ref.rejection_reason or "").strip()
    if not reason:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="rejection_reason is required")
    rows = _group_rows(db, ref)
    for p in rows:
        p.review_status = ReviewStatus.REJECTED
        p.rejection_reason = reason
    db.commit()
    search_cache.invalidate_page(str(ref.page_id))
    review_notices.refresh(db, ref.page_id)
    review_notices.tell_owner(db, ref.page_id, approved=False, names=review_notices.product_names(rows),
                              variants=len(rows), reason=reason)
    return ok({"rejected_count": len(rows)}, f"✗ Rejected {len(rows)} variant(s). Page owner can now edit and resubmit.")


@router.get("/{upload_id}")
def get_upload_details(upload_id: uuid.UUID,
                       admin: models.Admin = Depends(get_current_admin),
                       db: Session = Depends(get_db)):
    """View full details of a product pending review."""
    product = product_repo.get_by_id(db, upload_id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    return ok(_serialize(product), "Product details.")


@router.post("/{upload_id}/approve")
async def approve_upload(upload_id: uuid.UUID,
                         admin: models.Admin = Depends(get_current_admin),
                         db: Session = Depends(get_db)):
    """Approve a product: enqueue enrichment → review_status goes live on completion."""
    logger.info(f"[APPROVE] product={upload_id} admin={admin.email}")

    product = product_repo.get_by_id(db, upload_id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    if product.review_status != ReviewStatus.SUBMITTED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot approve product in '{product.review_status}' status. Must be 'submitted'.",
        )

    # Mark as processing so a page reload won't surface it in the pending list.
    product.review_status = ReviewStatus.PROCESSING
    job = job_tracker_service.create_job(db, "admin_approve", product.page_id, [upload_id], admin.id,
                                         groups={str(upload_id): product.group_key or str(upload_id)})
    db.commit()
    enrichment_reaper.mark_started()              # the hourly Maintenance checks it after the time limit
    logger.info(f"[APPROVE] job={job.id} created for product {upload_id}")

    pool = await get_arq_pool()
    await pool.enqueue_job("enrich_upload_task", str(job.id), str(upload_id), str(admin.id))
    logger.info(f"[APPROVE] enqueued enrich_upload_task job={job.id}")

    # C1 — approval will publish new/updated searchable content shortly; drop
    # any cached results for this page so customers see the new catalog on
    # their next query.
    search_cache.invalidate_page(str(product.page_id))
    review_notices.refresh(db, product.page_id)
    review_notices.tell_owner(db, product.page_id, approved=True, names=[product.product_name])

    return ok(
        {"job_id": str(job.id)},
        f"✅ Approval queued. Track progress at /api/admin/jobs/{job.id}/stream",
    )


@router.post("/{upload_id}/reject")
def reject_upload(upload_id: uuid.UUID, req: dict,
                  admin: models.Admin = Depends(get_current_admin),
                  db: Session = Depends(get_db)):
    """Reject a product with a reason. Page owner can fix and re-request review."""
    rejection_reason = (req.get("rejection_reason") or "").strip()
    if not rejection_reason:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="rejection_reason is required")

    product = product_repo.get_by_id(db, upload_id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    if product.review_status != ReviewStatus.SUBMITTED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot reject product in '{product.review_status}' status. Must be 'submitted'.",
        )

    product.review_status = ReviewStatus.REJECTED
    product.rejection_reason = rejection_reason
    db.commit()
    db.refresh(product)

    # C1 — a rejected product could previously have appeared in search
    # results if it was ever `live`. Drop the page cache so it disappears.
    search_cache.invalidate_page(str(product.page_id))
    review_notices.refresh(db, product.page_id)
    review_notices.tell_owner(db, product.page_id, approved=False, names=[product.product_name],
                              reason=rejection_reason)

    return ok(_serialize(product), "✗ Rejected. Page owner can now edit and resubmit.")


@router.post("/bulk-approve")
async def bulk_approve_uploads(payload: dict,
                               admin: models.Admin = Depends(get_current_admin),
                               db: Session = Depends(get_db)):
    """Bulk approve products in 'requested' status.

    Request body: { "upload_ids": ["id1", "id2"] }
    """
    raw_ids = payload.get("upload_ids", [])
    if not raw_ids:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No product IDs provided")

    try:
        product_ids = [uuid.UUID(str(i)) for i in raw_ids]
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid product ID format")

    products = [
        product_repo.get_by_id(db, pid)
        for pid in product_ids
    ]
    invalid = [p for p in products if not p or p.review_status != ReviewStatus.SUBMITTED]
    if invalid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{len(invalid)} products not found or not in 'submitted' status",
        )

    valid_products = [p for p in products if p]

    # Mark all as processing so a page reload won't surface them in the pending list.
    for p in valid_products:
        p.review_status = ReviewStatus.PROCESSING
    job = job_tracker_service.create_job(
        db, "admin_approve", valid_products[0].page_id, product_ids, admin.id,
        groups={str(p.id): p.group_key or str(p.id) for p in valid_products},
    )
    db.commit()
    enrichment_reaper.mark_started()              # the hourly Maintenance checks it after the time limit

    pool = await get_arq_pool()
    await pool.enqueue_job(
        "enrich_bulk_task",
        [str(pid) for pid in product_ids],
        str(job.id),
        str(admin.id),
    )
    logger.info(f"[BULK APPROVE] enqueued enrich_bulk_task job={job.id} count={len(product_ids)}")

    # C1 — bulk approvals will republish this page's catalog; drop cache
    # for every distinct page in the batch (usually one, but code is safe).
    for _page_id in {str(p.page_id) for p in valid_products}:
        search_cache.invalidate_page(_page_id)
    for _pid in {p.page_id for p in valid_products}:
        review_notices.refresh(db, _pid)
        page_rows = [p for p in valid_products if p.page_id == _pid]
        review_notices.tell_owner(db, _pid, approved=True, names=review_notices.product_names(page_rows),
                                  variants=len(page_rows))

    return ok(
        {"job_id": str(job.id), "approved_count": len(product_ids)},
        f"✅ Bulk approval queued. Track progress at /api/admin/jobs/{job.id}/stream",
    )
