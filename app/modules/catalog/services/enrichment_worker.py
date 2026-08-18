"""S7.M1 — ARQ task functions for the async enrichment queue.

These are the coroutines the arq worker executes. Each one is a thin
wrapper: opens a DB session, marks the JobTracker as processing, runs
the existing orchestrator, and marks the tracker completed / failed.

Keeping them in `services/` (not `routers/`) lets the worker import them
without dragging FastAPI in. The arq worker registers them via
`app.worker_settings.WorkerSettings.functions`.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any, Iterable

from app.core.database import SessionLocal
from app.integrations.openai_client import (
    NoActiveSubscriptionError,
    subscription_context,
)
from app.modules.catalog.repositories import product_upload_repo
from app.modules.catalog.services import job_tracker_service
from app.modules.catalog.services.batch_enrichment_orchestrator import get_orchestrator
from app.modules.catalog.services.intelligent_batch_processor import split_into_optimal_batches

logger = logging.getLogger(__name__)


def _to_uuid_list(raw: Iterable[Any]) -> list[uuid.UUID]:
    """arq serialises UUIDs as strings across the Redis boundary. Reverse
    that here so the rest of the code sees native UUIDs."""
    out = []
    for x in raw:
        out.append(x if isinstance(x, uuid.UUID) else uuid.UUID(str(x)))
    return out


async def enrich_upload_task(ctx: dict, job_id: str, upload_id: str, admin_id: str) -> dict:
    """Approve + enrich a single upload. Registered as `enrich_upload_task`.

    ctx is arq's per-worker context (redis pool, job id, retry count).
    """
    job_uuid = uuid.UUID(job_id)
    upload_uuid = uuid.UUID(upload_id)
    admin_uuid = uuid.UUID(admin_id)

    logger.info(f"[ARQ:enrich_upload] job={job_uuid} upload={upload_uuid} "
                f"try={ctx.get('job_try', 1)}")

    db = SessionLocal()
    try:
        job_tracker_service.mark_job_processing(db, job_uuid)

        upload = product_upload_repo.get_by_id(db, upload_uuid)
        if not upload:
            job_tracker_service.update_item_status(db, job_uuid, str(upload_uuid),
                                                   "failed", "Upload not found")
            job_tracker_service.mark_job_failed(db, job_uuid, "Upload not found")
            return {"status": "failed", "reason": "upload_not_found"}

        upload.submission_status = "approved"
        upload.approval_status = "approved"
        upload.admin_id = admin_uuid
        upload.approved_at = datetime.utcnow()
        db.commit()

        try:
            with subscription_context(upload.page_id):
                orchestrator = get_orchestrator(db)
                stats = await orchestrator.enrich_batch([upload], job_uuid, batch_index=0)
        except NoActiveSubscriptionError as exc:
            logger.warning(f"[ARQ:enrich_upload] gated job={job_uuid} err={exc}")
            job_tracker_service.mark_job_failed(db, job_uuid,
                                                f"Subscription inactive: {exc}")
            return {"status": "gated", "reason": "no_active_subscription"}

        logger.info(f"[ARQ:enrich_upload] complete job={job_uuid} stats={stats}")

        if stats["failed"] == 0:
            job_tracker_service.mark_job_completed(db, job_uuid)
        else:
            job_tracker_service.mark_job_failed(db, job_uuid, "Enrichment failed")
        return {"status": "done", "stats": stats}

    except Exception as e:
        error_msg = f"{type(e).__name__}: {e}"
        logger.error(f"[ARQ:enrich_upload] fatal job={job_uuid} err={error_msg}",
                     exc_info=True)
        try:
            job_tracker_service.mark_job_failed(db, job_uuid, error_msg)
        except Exception:
            pass
        raise
    finally:
        db.close()


async def enrich_bulk_task(ctx: dict, job_id: str, upload_ids: list[str],
                           admin_id: str) -> dict:
    """Approve + enrich a batch of uploads. Registered as `enrich_bulk_task`."""
    job_uuid = uuid.UUID(job_id)
    upload_uuids = _to_uuid_list(upload_ids)
    admin_uuid = uuid.UUID(admin_id)

    logger.info(f"[ARQ:enrich_bulk] job={job_uuid} count={len(upload_uuids)} "
                f"try={ctx.get('job_try', 1)}")

    db = SessionLocal()
    try:
        job_tracker_service.mark_job_processing(db, job_uuid)

        uploads = [product_upload_repo.get_by_id(db, uid) for uid in upload_uuids]
        uploads = [u for u in uploads if u]
        if not uploads:
            job_tracker_service.mark_job_failed(db, job_uuid, "No valid uploads found")
            return {"status": "failed", "reason": "no_valid_uploads"}

        invalid = [u for u in uploads
                   if u.submission_status not in ("under_review", "submitted_for_review")]
        if invalid:
            reason = f"{len(invalid)} uploads in invalid status"
            logger.warning(f"[ARQ:enrich_bulk] {reason}")
            for u in invalid:
                job_tracker_service.update_item_status(db, job_uuid, str(u.id),
                                                       "failed", reason)
            uploads = [u for u in uploads if u not in invalid]

        for upload in uploads:
            upload.submission_status = "approved"
            upload.approval_status = "approved"
            upload.admin_id = admin_uuid
            upload.approved_at = datetime.utcnow()
        db.commit()

        batches = split_into_optimal_batches(uploads)
        logger.info(f"[ARQ:enrich_bulk] {len(batches)} batches for job={job_uuid}")

        page_id = uploads[0].page_id
        try:
            with subscription_context(page_id):
                orchestrator = get_orchestrator(db)
                stats = await orchestrator.enrich_multiple_batches(batches, job_uuid,
                                                                    max_retries=3)
        except NoActiveSubscriptionError as exc:
            logger.warning(f"[ARQ:enrich_bulk] gated job={job_uuid} err={exc}")
            job_tracker_service.mark_job_failed(db, job_uuid,
                                                f"Subscription inactive: {exc}")
            return {"status": "gated", "reason": "no_active_subscription"}

        logger.info(f"[ARQ:enrich_bulk] complete job={job_uuid} stats={stats}")

        job_tracker_service.mark_job_completed(db, job_uuid)
        return {"status": "done", "stats": stats}

    except Exception as e:
        error_msg = f"{type(e).__name__}: {e}"
        logger.error(f"[ARQ:enrich_bulk] fatal job={job_uuid} err={error_msg}",
                     exc_info=True)
        try:
            job_tracker_service.mark_job_failed(db, job_uuid, error_msg)
        except Exception:
            pass
        raise
    finally:
        db.close()
