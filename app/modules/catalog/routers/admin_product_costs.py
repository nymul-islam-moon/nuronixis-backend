"""Admin endpoint to view products with costs.

Page owners cannot see costs (hidden from them).
Only admins can view products with enrichment costs per product.
"""
import uuid
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.auth import get_current_admin
from app import models, schemas
from app.modules.pages.services import page_service
from app.modules.catalog.repositories import product_repo
from app.core.api_response import ok
from pydantic import BaseModel
from typing import Optional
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
    created_at: str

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
    created_at: str

    model_config = {"from_attributes": True}


@router.get("")
def list_products_admin(page_id: uuid.UUID, offset: int = 0, limit: int = 20,
                        admin: models.Admin = Depends(get_current_admin),
                        db: Session = Depends(get_db)):
    """Admin lists all products in a page WITH costs displayed.

    Only admin can see cost_usd and cost_bdt columns.
    """
    page = page_service.get_page(db, page_id)
    if not page:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")

    products = db.query(models.Product).filter(
        models.Product.page_id == page_id
    ).order_by(models.Product.created_at.desc()).offset(offset).limit(limit).all()

    return ok(
        [ProductWithCostResponse.model_validate(p) for p in products],
        f"Found {len(products)} products with costs."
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

    products = db.query(models.Product).filter(
        models.Product.page_id == page_id
    ).all()

    total_products = len(products)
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
