"""Product Search Service — wrapper around search.py's 4-layer cascade.

Not currently wired to any live endpoint (no router imports this).
"""

from sqlalchemy.orm import Session
from typing import Optional, List, Dict, Any
from uuid import UUID
import asyncio

from app import search
from app.services.base_service import BaseService


class ProductSearchService(BaseService):
    """Wraps search.search_products (4-layer cascade with embedding cache)."""

    async def search_products_hybrid(
        self,
        customer_id: UUID,
        query: str,
        category: Optional[str] = None,
        limit: int = 5,
    ) -> Dict[str, Any]:
        """4-layer cascade search: exact → fuzzy → fulltext → semantic (with embedding cache)."""
        if not query or not query.strip():
            self.log_warning("Empty query received")
            return {
                "results": [],
                "tier": "none",
                "message": "Query cannot be empty",
            }

        self.log_info(
            f"Starting hybrid search",
            extra={
                "customer_id": str(customer_id),
                "query": query,
                "category": category,
                "limit": limit,
            }
        )

        try:
            result = await search.search_products(
                db=self.db,
                customer_id=customer_id,
                query=query,
                category=category,
                limit=limit,
            )

            self.log_info(
                f"Search complete",
                extra={
                    "customer_id": str(customer_id),
                    "query": query,
                    "results": len(result.get("results", [])),
                    "tier": result.get("tier"),
                }
            )

            return result

        except Exception as e:
            self.log_error(f"Search failed", exc=e, extra={"customer_id": str(customer_id), "query": query})
            return {
                "results": [],
                "tier": "none",
                "message": "Search failed",
            }

    async def search_by_category(
        self,
        customer_id: UUID,
        category: str,
        limit: int = 5
    ) -> List[Dict[str, Any]]:
        """List products in a specific category (no ranking, just filtering).

        Used for category browsing (not search).

        Args:
            customer_id: Business customer UUID
            category: Category name to filter
            limit: Max results

        Returns:
            List of products
        """
        from app import models

        self.log_info(
            f"Listing products by category",
            extra={"customer_id": str(customer_id), "category": category}
        )

        products = (
            self.db.query(models.Product)
            .filter(
                models.Product.customer_id == customer_id,
                models.Product.category == category
            )
            .limit(limit)
            .all()
        )

        return [self._serialize_product(p) for p in products]

    def get_product_details(
        self,
        customer_id: UUID,
        product_id: UUID
    ) -> Optional[Dict[str, Any]]:
        """Get full product details including enrichment.

        Used by product detail pages.

        Args:
            customer_id: Business customer UUID
            product_id: Product UUID

        Returns:
            Full product data or None if not found
        """
        from app import models

        product = (
            self.db.query(models.Product)
            .filter(
                models.Product.customer_id == customer_id,
                models.Product.id == product_id
            )
            .first()
        )

        if not product:
            self.log_warning(
                f"Product not found",
                extra={"customer_id": str(customer_id), "product_id": str(product_id)}
            )
            return None

        return {
            "id": str(product.id),
            "product_name": product.product_name,
            "category": product.category,
            "price": float(product.price) if product.price else 0,
            "discount_price": float(product.discount_price) if product.discount_price else None,
            "stock": product.stock,
            "description": product.description,
            "post_link": product.post_link,
            "search_text": product.search_text,
            "enriched_metadata": product.enriched_metadata,
            "attributes": product.attributes,
            "created_at": product.created_at.isoformat() if product.created_at else None,
        }

    # ========== PRIVATE HELPERS ==========

    def _serialize_product(self, product: Any) -> Dict[str, Any]:
        """Convert product ORM object to dict."""
        return {
            "id": str(product.id),
            "product_name": product.product_name,
            "category": product.category,
            "price": float(product.price) if product.price else 0,
            "discount_price": float(product.discount_price) if product.discount_price else None,
            "stock": product.stock,
            "relevance_score": 0.0,  # No ranking for category browse
            "match_layer": "category_browse",
        }
