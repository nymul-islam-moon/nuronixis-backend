"""ARQ task for async CSV imports.

Creates Product rows directly (review_status='pending') — no staging table.
Page owner still needs to request review; admin still needs to approve for
the product to become live. This replaces the old ProductUpload draft creation.
"""
from __future__ import annotations

import logging
import uuid
from collections import Counter
from typing import Any

from app.core.database import SessionLocal
from app import models
from app.modules.catalog.services import job_tracker_service, variant_service
from app.modules.catalog.services.product_upload_validation import validate_product_upload
from app.constants import ReviewStatus

logger = logging.getLogger(__name__)


async def import_csv_rows_task(ctx: dict, job_id: str, page_id: str,
                               rows: list[dict[str, Any]]) -> dict:
    """Ingest CSV-derived product rows directly into the products table as pending.

    Each row lands with review_status='pending'. The page owner then requests review
    and admin approves for the product to go live. Synthetic slot IDs of the form
    `csv-row-N` are used for SSE progress tracking (matches the JobTracker seeded
    by the router).
    """
    job_uuid = uuid.UUID(job_id)
    page_uuid = uuid.UUID(page_id)

    logger.info(f"[ARQ:csv_import] job={job_uuid} page={page_uuid} rows={len(rows)}")

    from app.integrations.arq_queue import mark_page_busy, mark_page_idle
    redis = ctx.get("redis")
    if redis is not None:
        await mark_page_busy(redis, page_id)

    db = SessionLocal()
    created = 0
    failed = 0
    fail_reasons: Counter = Counter()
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
                if not is_valid:
                    # Phase 2 (subscription cost fix): CSV rows that exceed
                    # field-length/token limits are rejected outright, not
                    # inserted with a warning — an unbounded description here
                    # would otherwise reach the LLM enrichment prompt uncapped.
                    failed += 1
                    reason = "; ".join(e.get("error", "") for e in errors)
                    fail_reasons[reason] += 1
                    job_tracker_service.update_item_status(
                        db, job_uuid, slot_id, "failed",
                        f"❌ Row {row_num}: rejected — {reason}",
                    )
                    continue

                product = models.Product(
                    page_id=page_uuid,
                    product_name=payload.get("product_name"),
                    category=payload.get("category"),
                    description=payload.get("description"),
                    price=payload.get("price"),
                    discount_price=payload.get("discount_price"),
                    stock=payload.get("stock"),
                    post_link=payload.get("post_link"),
                    base_name=payload.get("base_name") or payload.get("product_name"),
                    group_key=payload.get("group_key"),
                    variant_attrs=payload.get("attrs") or {},
                    review_status=ReviewStatus.PENDING,
                )
                db.add(product)
                if product.group_key:
                    variant_service.ensure_code(db, page_uuid, product.group_key)
                db.commit()
                created += 1
                job_tracker_service.update_item_status(
                    db, job_uuid, slot_id, "completed",
                    f"✅ Row {row_num}: created as pending",
                )
            except Exception as exc:
                failed += 1
                db.rollback()
                error_msg = f"{type(exc).__name__}: {exc}"
                fail_reasons[error_msg] += 1
                logger.warning(f"[ARQ:csv_import] row {row_num} failed: {error_msg}")
                job_tracker_service.update_item_status(
                    db, job_uuid, slot_id, "failed",
                    f"❌ Row {row_num}: {error_msg}",
                )

        job_tracker_service.mark_job_completed(db, job_uuid)
        logger.info(f"[ARQ:csv_import] done job={job_uuid} created={created} failed={failed}")
        if failed:
            # Per-row reasons live on the job items; this puts the summary in
            # the logs so a failed import is visible in System Monitor.
            top = "; ".join(f"{r} (x{n})" for r, n in fail_reasons.most_common(3))
            logger.warning(f"[ARQ:csv_import] job={job_uuid} page={page_uuid} {failed} of {created + failed} "
                           f"row(s) failed — top reasons: {top}")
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
        if redis is not None:
            await mark_page_idle(redis, page_id)
