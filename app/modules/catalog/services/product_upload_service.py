"""ProductUpload service — thin façade over product_upload_repo so routers
never touch db.query() directly. Complex flows (enrichment, orchestrator,
review) still live in their own service modules; this one owns the simple
read paths that the admin/page routers need."""
from __future__ import annotations

from sqlalchemy.orm import Session

from app import models
from app.modules.catalog.repositories import product_upload_repo


def list_awaiting_review(
    db: Session, offset: int = 0, limit: int = 20
) -> list[models.ProductUpload]:
    """Uploads in submitted_for_review / under_review — admin's queue."""
    return product_upload_repo.list_awaiting_review(db, offset=offset, limit=limit)
