"""ProductUpload service — thin façade over product_upload_repo so routers
never touch db.query() directly. Complex flows (enrichment, orchestrator,
review) still live in their own service modules; this one owns the simple
read paths that the admin/page routers need."""
from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app import models
from app.modules.catalog.repositories import product_upload_repo
from app.modules.catalog.services.token_estimator import estimate_product_tokens


def list_awaiting_review(
    db: Session, offset: int = 0, limit: int = 20
) -> list[models.ProductUpload]:
    """Uploads in submitted_for_review / under_review — admin's queue."""
    return product_upload_repo.list_awaiting_review(db, offset=offset, limit=limit)


# S7.M4 statuses the page owner can still cancel / submit — matches the
# backend allow-list in submit_for_review.
COST_ESTIMATE_ELIGIBLE_STATUSES = frozenset({"draft", "rejected"})


def estimate_upload_cost(
    db: Session, page_id: uuid.UUID, upload_ids: list[uuid.UUID]
) -> dict:
    """S7.M4 — Gate G4: page owner asks "what will this cost me?" before
    committing to a batch of submissions. Fans through the existing
    `estimate_product_tokens` estimator (tiktoken-backed) so the number the
    UI shows is the same one the admin sees post-approval.

    Returns per-item estimates + aggregates; upload IDs that don't belong
    to the page, that are already submitted / approved / live, or that are
    missing are surfaced in `skipped` with a reason so the UI can render
    them as a warning strip. Wildly cheap by design — pure CPU + one
    SELECT per id."""
    items: list[dict] = []
    skipped: list[dict] = []
    total_tokens = 0
    total_usd = 0.0
    total_bdt = 0.0
    for uid in upload_ids:
        upload = product_upload_repo.get_by_id(db, uid)
        if upload is None:
            skipped.append({"upload_id": str(uid), "reason": "not_found"})
            continue
        if upload.page_id != page_id:
            skipped.append({"upload_id": str(uid), "reason": "forbidden"})
            continue
        if (upload.submission_status or "draft") not in COST_ESTIMATE_ELIGIBLE_STATUSES:
            skipped.append({
                "upload_id": str(uid),
                "reason": f"status_{upload.submission_status}",
            })
            continue
        est = estimate_product_tokens(
            upload.product_name or "",
            upload.category or "",
            upload.description or "",
        )
        items.append({
            "upload_id": str(uid),
            "product_name": upload.product_name,
            "estimated_tokens": est["estimated_tokens"],
            "estimated_cost_usd": est["estimated_cost_usd"],
            "estimated_cost_bdt": est["estimated_cost_bdt"],
        })
        total_tokens += est["estimated_tokens"]
        total_usd += est["estimated_cost_usd"]
        total_bdt += est["estimated_cost_bdt"]

    return {
        "items": items,
        "skipped": skipped,
        "counts": {
            "eligible": len(items),
            "skipped": len(skipped),
        },
        "total_estimated_tokens": total_tokens,
        "total_estimated_cost_usd": round(total_usd, 6),
        "total_estimated_cost_bdt": round(total_bdt, 4),
    }
