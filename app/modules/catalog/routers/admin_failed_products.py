"""Admin endpoints for reviewing and deleting failed product-upload rows.
Master plan section 3.6."""
import uuid
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.schemas_admin import FailedProductOut
from app.modules.catalog.repositories import failed_product_repo
from app.modules.catalog.services import failed_product_service
from app.core.api_response import ApiResponse, ok, paginated
from app.core.list_query import ListParams, list_params

router = APIRouter(prefix="/api/admin/pages", tags=["admin:failed-products"])
_ADMIN = auth.get_current_admin


@router.get("/{page_id}/failed-products", response_model=ApiResponse)
def list_failed(page_id: uuid.UUID,
                params: ListParams = Depends(list_params),
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    """One page of failed product rows: ?offset&limit&q&sort&order (sort: created_at, product_name)."""
    items, total = failed_product_repo.list_page_rows(db, page_id, params)
    out = [FailedProductOut.model_validate(fp).model_dump() for fp in items]
    return paginated(out, total, params.offset, params.limit, "Failed products retrieved.")


@router.delete("/{page_id}/failed-products/{fp_id}", response_model=ApiResponse)
def delete_failed(page_id: uuid.UUID, fp_id: uuid.UUID,
                  admin: models.Admin = Depends(_ADMIN),
                  db: Session = Depends(get_db)):
    fp = failed_product_repo.get_by_id(db, fp_id)
    if not fp or fp.page_id != page_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Failed product row not found.")
    failed_product_repo.delete(db, fp)
    failed_product_service.after_removed(db, page_id)
    return ok(None, "Failed product row deleted.")


@router.delete("/{page_id}/failed-products", response_model=ApiResponse)
def clear_failed(page_id: uuid.UUID,
                 admin: models.Admin = Depends(_ADMIN),
                 db: Session = Depends(get_db)):
    n = failed_product_repo.delete_all_for_page(db, page_id)
    failed_product_service.after_removed(db, page_id)
    return ok({"deleted": n}, f"Cleared {n} failed product row(s).")
