"""S7.M5 — ARQ task for async CSV imports.

Same pattern as `enrichment_worker.py`: a thin coroutine that opens its
own DB session, marks the JobTracker as processing, walks each row, and
records success/failure into the tracker so the existing SSE stream can
surface progress to the page owner without any router-side polling.

CSV imports create draft ProductUpload rows — they do NOT auto-approve
or auto-enrich. Reaching LIVE still requires the page owner to submit
the drafts (S7.M3 batch flow) and the admin to approve them (which
enqueues the S7.M1 enrichment task).
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from app.core.database import SessionLocal
from app.modules.catalog.repositories import product_upload_repo
from app.modules.catalog.services import job_tracker_service
from app.modules.catalog.services.product_upload_validation import validate_product_upload

logger = logging.getLogger(__name__)


async def import_csv_rows_task(ctx: dict, job_id: str, page_id: str,
                               rows: list[dict[str, Any]]) -> dict:
    """Ingest a batch of CSV-derived product rows into ProductUpload drafts.

    `rows` is the pre-parsed list produced by the router — each dict has
    the same shape ProductUploadCreate expects, plus a `_row_num` slot the
    tracker uses so the frontend can point at the specific line that
    failed. Synthetic upload_ids of the form `csv-row-N` were seeded into
    the JobTracker by the router; this task updates each of those slots.
    """
    job_uuid = uuid.UUID(job_id)
    page_uuid = uuid.UUID(page_id)

    logger.info(f"[ARQ:csv_import] job={job_uuid} page={page_uuid} rows={len(rows)}")

    db = SessionLocal()
    created = 0
    failed = 0
    try:
        job_tracker_service.mark_job_processing(db, job_uuid)

        for row in rows:
            row_num = row.get("_row_num", 0)
            slot_id = f"csv-row-{row_num}"
            payload = {k: v for k, v in row.items() if k != "_row_num"}
            try:
                job_tracker_service.update_item_status(
                    db, job_uuid, slot_id, "processing",
                    f"Row {row_num}: {payload.get('product_name') or '(no name)'}",
                )

                is_valid, errors = validate_product_upload(payload)
                product_upload_repo.create(db, page_uuid, {
                    **payload,
                    "is_valid": is_valid,
                    "validation_errors": errors,
                    "submission_status": "draft",
                })
                created += 1
                job_tracker_service.update_item_status(
                    db, job_uuid, slot_id, "completed",
                    f"✅ Row {row_num}: draft created" + ("" if is_valid else " (validation issues)"),
                )
            except Exception as exc:
                failed += 1
                error_msg = f"{type(exc).__name__}: {exc}"
                logger.warning(f"[ARQ:csv_import] row {row_num} failed: {error_msg}")
                job_tracker_service.update_item_status(
                    db, job_uuid, slot_id, "failed",
                    f"❌ Row {row_num}: {error_msg}",
                )

        job_tracker_service.mark_job_completed(db, job_uuid)
        logger.info(f"[ARQ:csv_import] done job={job_uuid} created={created} failed={failed}")
        return {"status": "done", "created": created, "failed": failed}

    except Exception as e:
        error_msg = f"{type(e).__name__}: {e}"
        logger.error(f"[ARQ:csv_import] fatal job={job_uuid} err={error_msg}", exc_info=True)
        try:
            job_tracker_service.mark_job_failed(db, job_uuid, error_msg)
        except Exception:
            pass
        raise
    finally:
        db.close()
