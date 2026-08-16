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
from app.core.api_response import ApiResponse, ok, paginated
from app.shared.system_log import system_log

router = APIRouter(prefix="/api/admin/pages", tags=["admin:failed-products"])
_ADMIN = auth.get_current_admin


@router.get("/{page_id}/failed-products", response_model=ApiResponse)
def list_failed(page_id: uuid.UUID,
                offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=500),
                admin: models.Admin = Depends(_ADMIN),
                db: Session = Depends(get_db)):
    items = failed_product_repo.list_for_page(db, page_id, offset, limit)
    total = failed_product_repo.count_for_page(db, page_id)
    out = [FailedProductOut.model_validate(fp).model_dump() for fp in items]
    return paginated(out, total, offset, limit, "Failed products retrieved.")


@router.delete("/{page_id}/failed-products/{fp_id}", response_model=ApiResponse)
def delete_failed(page_id: uuid.UUID, fp_id: uuid.UUID,
                  admin: models.Admin = Depends(_ADMIN),
                  db: Session = Depends(get_db)):
    fp = failed_product_repo.get_by_id(db, fp_id)
    if not fp or fp.page_id != page_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Failed product row not found.")
    failed_product_repo.delete(db, fp)
    system_log("failed_product_deleted", page_id=str(page_id), fp_id=str(fp_id), by_admin=admin.email)
    return ok(None, "Failed product row deleted.")


@router.delete("/{page_id}/failed-products", response_model=ApiResponse)
def clear_failed(page_id: uuid.UUID,
                 admin: models.Admin = Depends(_ADMIN),
                 db: Session = Depends(get_db)):
    n = failed_product_repo.delete_all_for_page(db, page_id)
    system_log("failed_products_cleared", page_id=str(page_id), count=n, by_admin=admin.email)
    return ok({"deleted": n}, f"Cleared {n} failed product row(s).")
