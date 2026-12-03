"""Admin endpoint to view products with costs.

Page owners cannot see costs (hidden from them).
Only admins can view products with enrichment costs per product.
"""
import uuid
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.auth import get_current_admin
from app import models
from app.modules.pages.services import page_service
from app.modules.catalog.services import product_service
from app.core.api_response import ok, paginated
from app.core.list_query import ListParams, list_params
from pydantic import BaseModel
from typing import Optional
from datetime import datetime
from decimal import Decimal

router = APIRouter(prefix="/api/admin/pages/{page_id}/products", tags=["admin-products"])


class ProductWithCostResponse(BaseModel):
    """Product details WITH cost (admin only)."""
    id: uuid.UUID
    page_id: uuid.UUID
    product_name: str
    category: Optional[str]
    price: Optional[Decimal]
    stock: Optional[int]
    description: Optional[str]
    cost_usd: Optional[Decimal]  # LLM + embedding cost
    cost_bdt: Optional[Decimal]  # LLM + embedding cost
    normalization_status: Optional[str]
    sale_status: str
    created_at: datetime

    model_config = {"from_attributes": True}


class ProductWithoutCostResponse(BaseModel):
    """Product details WITHOUT cost (page owner view)."""
    id: uuid.UUID
    page_id: uuid.UUID
    product_name: str
    category: Optional[str]
    price: Optional[Decimal]
    stock: Optional[int]
    description: Optional[str]
    normalization_status: Optional[str]
    created_at: datetime

    model_config = {"from_attributes": True}


@router.get("")
def list_products_admin(page_id: uuid.UUID, params: ListParams = Depends(list_params),
                        admin: models.Admin = Depends(get_current_admin),
                        db: Session = Depends(get_db)):
    """One page of a Page's products WITH costs: ?offset&limit&q&sort&order (sort: created_at, product_name,
    price, stock, cost_usd). Only admin can see cost_usd and cost_bdt."""
    page = page_service.get_page(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")

    products, total = product_service.list_page_rows(db, page_id, params)
    return paginated(
        [ProductWithCostResponse.model_validate(p) for p in products],
        total, params.offset, params.limit, "Products retrieved.",
    )


@router.get("/summary")
def products_cost_summary(page_id: uuid.UUID, admin: models.Admin = Depends(get_current_admin),
                          db: Session = Depends(get_db)):
    """Admin views cost summary for a page.

    Total products, total cost (USD + BDT), average cost per product.
    """
    page = page_service.get_page(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")

    products = product_service.list_all_page_products(db, page_id)

    total_products = len({p.group_key or str(p.id) for p in products})     # a product with its variants once
    total_cost_usd = sum(p.cost_usd or Decimal("0") for p in products)
    total_cost_bdt = sum(p.cost_bdt or Decimal("0") for p in products)
    avg_cost_usd = total_cost_usd / total_products if total_products > 0 else Decimal("0")
    avg_cost_bdt = total_cost_bdt / total_products if total_products > 0 else Decimal("0")

    return ok(
        {
            "page_id": page_id,
            "total_products": total_products,
            "total_cost_usd": float(total_cost_usd),
            "total_cost_bdt": float(total_cost_bdt),
            "avg_cost_per_product_usd": float(avg_cost_usd),
            "avg_cost_per_product_bdt": float(avg_cost_bdt)
        },
        "Cost summary retrieved."
    )
