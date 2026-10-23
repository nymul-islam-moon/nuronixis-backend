"""Bulk-delete helpers for the S6.M15 hard-delete cascade.

Wipes every per-page row for a given page_id per Appendix F.3 (PageAccount,
Product, ProductUpload history, Order history, order groups, saved checkout
info, stock-request waiting lists, ConversationSession, PageCostSummary).
Keeps: the Page row (login credentials + Meta id), BusinessProfile
(merchant re-onboard convenience), Purchase (financial audit),
and any global tables (IntentCache / UnrecognizedQuery — no page_id).

Order matters: children before parents.
"""
from __future__ import annotations

import uuid

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app import models


def _bulk_delete(db: Session, stmt) -> int:
    result = db.execute(stmt)
    return result.rowcount or 0


def wipe_for_page(db: Session, page_id: uuid.UUID) -> dict[str, int]:
    """Delete every per-page row per Appendix F.3. Commits at the end.
    Returns per-table row counts for the audit log."""
    counts: dict[str, int] = {}

    order_ids = select(models.Order.id).where(models.Order.page_id == page_id)
    counts["order_items"] = _bulk_delete(
        db,
        delete(models.OrderItem).where(models.OrderItem.order_id.in_(order_ids)),
    )
    counts["orders"] = _bulk_delete(
        db, delete(models.Order).where(models.Order.page_id == page_id)
    )

    counts["order_groups"] = _bulk_delete(
        db, delete(models.OrderGroup).where(models.OrderGroup.page_id == page_id)
    )
    counts["customer_checkout_info"] = _bulk_delete(
        db, delete(models.CustomerCheckoutInfo).where(models.CustomerCheckoutInfo.page_id == page_id)
    )
    counts["stock_requests"] = _bulk_delete(
        db, delete(models.StockRequest).where(models.StockRequest.page_id == page_id)
    )

    counts["failed_products"] = _bulk_delete(
        db,
        delete(models.FailedProduct).where(models.FailedProduct.page_id == page_id),
    )
    counts["job_trackers"] = _bulk_delete(
        db, delete(models.JobTracker).where(models.JobTracker.page_id == page_id)
    )
    counts["upload_jobs"] = _bulk_delete(
        db, delete(models.UploadJob).where(models.UploadJob.page_id == page_id)
    )

    counts["products"] = _bulk_delete(
        db, delete(models.Product).where(models.Product.page_id == page_id)
    )

    counts["conversation_sessions"] = _bulk_delete(
        db,
        delete(models.ConversationSession).where(
            models.ConversationSession.page_id == page_id
        ),
    )

    counts["page_accounts"] = _bulk_delete(
        db, delete(models.PageAccount).where(models.PageAccount.page_id == page_id)
    )

    counts["page_cost_summary"] = _bulk_delete(
        db, delete(models.PageCostSummary).where(models.PageCostSummary.page_id == page_id)
    )

    db.commit()
    return counts
