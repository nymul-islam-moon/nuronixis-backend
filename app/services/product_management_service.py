"""Product Management Service - CRUD Operations.

Encapsulates:
- List products (paginated)
- Delete single product
- Delete all products
- Schema management

Used by both customer and admin endpoints.
"""

from sqlalchemy.orm import Session
from typing import List, Dict, Any, Optional
from uuid import UUID

from app import models
from app.services.base_service import BaseService


class ProductManagementService(BaseService):
    """CRUD operations for customer's product catalog."""

    def list_products(
        self,
        customer_id: UUID,
        skip: int = 0,
        limit: int = 50
    ) -> List[Dict[str, Any]]:
        """List products with pagination.

        Args:
            customer_id: Business customer UUID
            skip: Offset for pagination
            limit: Max results per page

        Returns:
            List of product dicts
        """
        self.log_info(
            f"Listing products",
            extra={"customer_id": str(customer_id), "skip": skip, "limit": limit}
        )

        products = (
            self.db.query(models.Product)
            .filter(models.Product.customer_id == customer_id)
            .order_by(models.Product.created_at.desc(), models.Product.id)
            .offset(skip)
            .limit(limit)
            .all()
        )

        return [self._serialize_product(p) for p in products]

    def get_product_count(self, customer_id: UUID) -> int:
        """Get total product count.

        Args:
            customer_id: Business customer UUID

        Returns:
            Total number of products
        """
        count = self.db.query(models.Product).filter(
            models.Product.customer_id == customer_id
        ).count()

        return count

    def delete_product(
        self,
        product_id: UUID,
        customer_id: UUID
    ) -> Dict[str, Any]:
        """Delete single product.

        Args:
            product_id: Product UUID
            customer_id: Business customer UUID (ownership check)

        Returns:
            {"status": "success", "deleted_product_id": product_id}
        """
        product = self.db.query(models.Product).filter(
            models.Product.id == product_id,
            models.Product.customer_id == customer_id
        ).first()

        if not product:
            self.log_warning(
                f"Product not found",
                extra={"product_id": str(product_id), "customer_id": str(customer_id)}
            )
            return None

        self.log_info(f"Deleting product", extra={"product_id": str(product_id)})

        self.db.delete(product)
        self.db.commit()

        return {"status": "success", "deleted_product_id": str(product_id)}

    def delete_all_products(self, customer_id: UUID) -> Dict[str, Any]:
        """Delete all products for a customer.

        Used when clearing test data or during account cleanup.

        Args:
            customer_id: Business customer UUID

        Returns:
            {"status": "success", "deleted_count": int}
        """
        self.log_info(f"Deleting all products", extra={"customer_id": str(customer_id)})

        deleted_count = self.db.query(models.Product).filter(
            models.Product.customer_id == customer_id
        ).delete()

        self.db.commit()

        self.log_info(f"Deleted all products", extra={"count": deleted_count})

        return {"status": "success", "deleted_count": deleted_count}

    def get_schema(self, customer_id: UUID) -> Optional[Dict[str, Any]]:
        """Get product schema (merged categories + fields).

        Args:
            customer_id: Business customer UUID

        Returns:
            Schema dict or None if not found
        """
        schema_record = self.db.query(models.ProductSchema).filter(
            models.ProductSchema.customer_id == customer_id
        ).first()

        if not schema_record:
            return None

        return schema_record.schema

    # ========== PRIVATE HELPERS ==========

    def _serialize_product(self, product: models.Product) -> Dict[str, Any]:
        """Convert product ORM object to dict."""
        return {
            "id": str(product.id),
            "product_name": product.product_name,
            "category": product.category,
            "price": float(product.price) if product.price else 0.0,
            "discount_price": float(product.discount_price) if product.discount_price else None,
            "stock": product.stock,
            "description": product.description,
            "post_link": product.post_link,
            "created_at": product.created_at.isoformat() if product.created_at else None,
        }
