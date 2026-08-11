"""Page owner endpoint to view their products (WITHOUT costs).

Page operators can see their products but NOT the enrichment costs.
"""
import uuid
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from app.database import get_db
from app.auth import get_current_page
from app import models
from app.api_response import ok
from pydantic import BaseModel, model_validator
from typing import Optional
from decimal import Decimal

router = APIRouter(prefix="/api/page/products", tags=["page-products"])


class ProductResponse(BaseModel):
    """Product details (page owner view - NO costs)."""
    id: uuid.UUID
    page_id: uuid.UUID
    product_name: str
    category: Optional[str]
    price: Optional[Decimal]
    discount_price: Optional[Decimal]
    stock: Optional[int]
    description: Optional[str]
    post_link: str
    normalization_status: Optional[str]
    status: str = "live"
    enriched_metadata: Optional[dict]
    created_at: str

    model_config = {"from_attributes": True}

    @model_validator(mode="after")
    def compute_status(self) -> "ProductResponse":
        mapping = {"ok": "live", "partial": "enriching", "failed": "rejected"}
        self.status = mapping.get(self.normalization_status or "", "draft")
        return self


@router.get("")
def list_my_products(offset: int = 0, limit: int = 20,
                     page: models.Page = Depends(get_current_page),
                     db: Session = Depends(get_db)):
    """Page operator views their own products (costs are hidden).

    Returns products without cost information.
    """
    products = db.query(models.Product).filter(
        models.Product.page_id == page.id,
        models.Product.normalization_status == "ok"
    ).order_by(models.Product.created_at.desc()).offset(offset).limit(limit).all()

    return ok(
        [ProductResponse.model_validate(p) for p in products],
        f"Found {len(products)} products."
    )


@router.get("/{product_id}")
def get_product(product_id: uuid.UUID, page: models.Page = Depends(get_current_page),
                db: Session = Depends(get_db)):
    """Page operator views product details (costs hidden)."""
    product = db.query(models.Product).filter(
        models.Product.id == product_id,
        models.Product.page_id == page.id
    ).first()

    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    return ok(
        ProductResponse.model_validate(product),
        "Product retrieved."
    )
