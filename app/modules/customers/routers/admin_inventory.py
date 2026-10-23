"""Admin-only inventory adjustment endpoint. Extracted from main.py."""
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.core.api_response import ok
from app.modules.customers.services import inventory
from app.modules.catalog.services.search import search_cache


router = APIRouter(prefix="/api/inventory", tags=["admin-inventory"])


@router.post("/adjust/{product_id}")
def adjust_stock_manual(
    product_id: str,
    new_stock: int,
    reason: str = "manual_adjustment",
    admin: models.Admin = Depends(auth.get_current_admin),
    db: Session = Depends(get_db),
):
    """Manual stock adjustment (admin only)."""
    success, message = inventory.update_stock_manually(db, product_id, new_stock, reason)
    if not success:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=message)
    promoted = inventory.promote_preorders(db, product_id)
    # Admin adjustments are rare; dropping every page's cached results is
    # simpler than resolving the product's page here.
    search_cache.clear_all()
    return ok({"promoted_preorders": promoted}, message)
