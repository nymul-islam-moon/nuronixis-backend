"""Product service — cross-module read helpers so other modules never
import from modules.catalog.repositories directly (module-boundary rule 2)."""
import uuid
from sqlalchemy.orm import Session
from app import models
from app.modules.catalog.repositories import product_repo


def count_products_for_page(db: Session, page_id: uuid.UUID) -> int:
    return product_repo.count_for_page(db, page_id)


def list_page_products(
    db: Session,
    page_id: uuid.UUID,
    offset: int = 0,
    limit: int = 20,
    only_ok: bool = False,
) -> list[models.Product]:
    """List products for a page (newest first). If only_ok, restrict to
    normalization_status == 'ok' (the page-owner view)."""
    return product_repo.list_for_page(db, page_id, offset=offset, limit=limit, only_ok=only_ok)


def list_all_page_products(db: Session, page_id: uuid.UUID) -> list[models.Product]:
    """Return every product for a page (used by admin cost summary)."""
    return product_repo.list_all_for_page(db, page_id)


def get_page_product(
    db: Session, product_id: uuid.UUID, page_id: uuid.UUID
) -> models.Product | None:
    return product_repo.get_by_id_for_page(db, product_id, page_id)


def list_distinct_categories_for_page(
    db: Session, page_id: uuid.UUID
) -> list[str | None]:
    """Distinct category values present on the page's products."""
    return product_repo.list_distinct_categories_for_page(db, page_id)


def first_product_created_at_by_page(db, page_ids):
    """S3.M6 pass-through so admin metrics service can compute TTFV
    without touching catalog.repositories directly (rule 2)."""
    return product_repo.first_created_at_by_page(db, page_ids)


def list_products_by_category(
    db: Session,
    page_id: uuid.UUID,
    category: str,
    limit: int = 6,
) -> list[models.Product]:
    """Highest-stock-first products in a specific category on a page."""
    return product_repo.list_by_category_for_page(db, page_id, category, limit=limit)


# ── Bulk admin actions (S3.M2) ────────────────────────────────────────────

def bulk_action(db: Session, action: str, product_ids: list[uuid.UUID]) -> dict:
    """Admin-only bulk operation. Supported actions:
    - delete         → remove the row (cascade removes linked ProductUpload)
    - deactivate     → set stock = 0 (product exists, out-of-stock filters hide)
    - activate       → set stock = 1 (placeholder minimum; page owner edits)

    Plan's "activate/deactivate" mapped through stock because there is no
    dedicated is_active column. Returns per-id success/failure so the UI
    can render partial results.
    """
    from fastapi import HTTPException, status
    action = (action or "").lower().strip()
    if action not in ("delete", "activate", "deactivate"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Unknown bulk action: '{action}'")

    succeeded: list[str] = []
    failed: list[dict] = []
    for pid in product_ids:
        try:
            if action == "delete":
                name = product_repo.delete_by_id(db, pid)
                if not name:
                    failed.append({"product_id": str(pid), "error": "not_found"})
                    continue
            else:
                product = product_repo.get_by_id(db, pid)
                if not product:
                    failed.append({"product_id": str(pid), "error": "not_found"})
                    continue
                product_repo.set_stock(db, product, 0 if action == "deactivate" else 1)
            succeeded.append(str(pid))
        except Exception as exc:
            failed.append({"product_id": str(pid), "error": str(exc)})

    return {
        "action": action,
        "succeeded_count": len(succeeded),
        "failed_count": len(failed),
        "succeeded": succeeded,
        "failed": failed,
    }
