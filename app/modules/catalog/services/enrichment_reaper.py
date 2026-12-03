"""S8b — sweep products stuck in `processing`.

Approve commits `review_status=processing` and then enqueues the enrichment
job. If the enqueue fails, or the worker dies mid-job, nothing ever moves the
product on: it no longer shows in the pending list and never goes live.

This sweep (ARQ cron, see worker_settings) treats anything that has sat in
`processing` longer than the ARQ job timeout as failed, through the same
path a real enrichment failure takes: review_status=failed plus a
FailedProduct row (which refunds the upload slot and appears in the admin's
failed list, where it can be retried). It does not re-enqueue on its own, so
a slow-but-alive job is never enriched twice.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from app.constants import FailedProductErrorType, ReviewStatus
from app.core.database import SessionLocal
from app.integrations import scheduler_state
from app.modules.catalog.repositories import job_tracker_repo, product_repo
from app.modules.catalog.services import failed_product_service
from app.modules.catalog.services import job_tracker_service

logger = logging.getLogger(__name__)

# ARQ job_timeout is 2h (worker_settings); anything older than this cannot
# still be running.
STALE_AFTER = timedelta(minutes=150)
_REASON = "Enrichment never finished (job lost or timed out). Retry from the failed list."


def reap_stale_processing() -> dict:
    cutoff = datetime.utcnow() - STALE_AFTER
    db = SessionLocal()
    reaped_products = 0
    reaped_jobs = 0
    try:
        for product in product_repo.list_stale_processing(db, cutoff):
            try:
                product.review_status = ReviewStatus.FAILED
                db.commit()
                failed_product_service.record(
                    db,
                    page_id=product.page_id,
                    upload_id=product.id,
                    product_name=product.product_name,
                    category=product.category,
                    stage="enrichment",
                    reason=_REASON,
                    error_type=FailedProductErrorType.TRANSIENT,
                    error_details={"reaper": True},
                )
                reaped_products += 1
            except Exception as exc:  # noqa: BLE001 — one bad row must not stop the sweep
                db.rollback()
                logger.error("[REAPER] product %s: %s", product.id, exc)
        for job in job_tracker_repo.list_stale_active(db, cutoff):
            try:
                job_tracker_service.mark_job_failed(db, job.id, _REASON)
                reaped_jobs += 1
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                logger.error("[REAPER] job %s: %s", job.id, exc)
    finally:
        db.close()
    if reaped_products or reaped_jobs:
        logger.warning("[REAPER] marked %d stuck product(s) and %d job(s) failed", reaped_products, reaped_jobs)
    return {"products": reaped_products, "jobs": reaped_jobs}


def next_due() -> datetime | None:
    """When the oldest product still in `processing` would count as stuck (None when there is none)."""
    db = SessionLocal()
    try:
        oldest = product_repo.oldest_processing_updated_at(db)
    finally:
        db.close()
    return oldest + STALE_AFTER if oldest else None


def mark_started() -> None:
    """Products just went into `processing`: Maintenance looks for stuck ones once the time limit has passed."""
    scheduler_state.mark_due_at(scheduler_state.STUCK_PRODUCTS, datetime.utcnow() + STALE_AFTER)
