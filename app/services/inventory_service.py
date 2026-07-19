"""Inventory Service - Stock Management with Pessimistic Locking.

Encapsulates:
- Stock availability checks
- Atomic stock deduction (with SELECT...FOR UPDATE)
- Batch deduction (all-or-nothing)
- Manual adjustments (admin only)
- Audit logging

Used by both customer (via orders) and admin endpoints.
"""

from sqlalchemy.orm import Session
from typing import Tuple, List, Optional, Dict, Any
from uuid import UUID
from decimal import Decimal

from app import models, inventory
from app.services.base_service import BaseService


class InventoryService(BaseService):
    """Transactional inventory management with pessimistic row-level locking."""

    def check_stock_availability(
        self,
        product_id: UUID,
        required_quantity: int
    ) -> Tuple[bool, int, str]:
        """Read-only stock check (no locking).

        Safe to call from customer UI without holding locks.

        Args:
            product_id: Product UUID
            required_quantity: Quantity to check against

        Returns:
            (is_available, current_stock, message)
        """
        self.log_info(
            f"Checking stock availability",
            extra={"product_id": str(product_id), "required": required_quantity}
        )

        # Delegate to existing inventory module
        available, stock, msg = inventory.check_stock_availability(
            self.db,
            product_id,
            required_quantity
        )

        return available, stock, msg

    def validate_and_deduct(
        self,
        product_id: UUID,
        order_quantity: int,
        order_id: Optional[int] = None
    ) -> Tuple[bool, str, Optional[int]]:
        """Atomic validation + deduction with pessimistic locking (SELECT...FOR UPDATE).

        Used during order confirmation. Single product atomicity.

        Args:
            product_id: Product UUID
            order_quantity: Quantity to deduct
            order_id: Optional order ID for logging

        Returns:
            (success, message, remaining_stock or None if failed)
        """
        self.log_info(
            f"Validating and deducting stock",
            extra={"product_id": str(product_id), "quantity": order_quantity, "order_id": order_id}
        )

        # Delegate to existing inventory module
        success, msg, remaining = inventory.validate_and_deduct_stock(
            self.db,
            str(product_id),
            order_quantity,
            order_id
        )

        if success:
            self.log_info(f"Stock deduction successful", extra={"remaining": remaining})
        else:
            self.log_warning(f"Stock deduction failed: {msg}")

        return success, msg, remaining

    def validate_and_deduct_batch(
        self,
        items: List[Tuple[UUID, int]]
    ) -> Tuple[bool, List[str], int]:
        """All-or-nothing batch deduction for multiple products.

        Used during multi-item order confirmation.

        Args:
            items: List of (product_id, quantity) tuples

        Returns:
            (all_success, messages, failed_item_index or -1)
        """
        self.log_info(
            f"Batch stock validation",
            extra={"item_count": len(items)}
        )

        # Convert UUIDs to strings for inventory module
        string_items = [(str(pid), qty) for pid, qty in items]

        success, messages, failed_idx = inventory.validate_and_deduct_batch(
            self.db,
            string_items
        )

        if success:
            self.log_info(f"Batch deduction successful", extra={"items": len(items)})
        else:
            self.log_warning(f"Batch deduction failed at index {failed_idx}")

        return success, messages, failed_idx

    def get_snapshot(
        self,
        customer_id: UUID,
        limit: int = 100
    ) -> List[Dict[str, Any]]:
        """Get current inventory snapshot (read-only, no locking).

        Shows current stock levels for customer's products.

        Args:
            customer_id: Business customer UUID
            limit: Max products to return

        Returns:
            List of products with current stock
        """
        self.log_info(
            f"Getting inventory snapshot",
            extra={"customer_id": str(customer_id)}
        )

        # Delegate to existing inventory module
        snapshot = inventory.get_inventory_snapshot(
            self.db,
            str(customer_id),
            limit
        )

        return snapshot

    def update_manually(
        self,
        product_id: UUID,
        new_stock: int,
        reason: str = "manual_adjustment"
    ) -> Tuple[bool, str]:
        """Manual stock adjustment (admin only).

        Used for:
        - Inventory corrections
        - Damage/loss adjustments
        - Returns processing

        Args:
            product_id: Product UUID
            new_stock: New stock level (absolute, not delta)
            reason: Reason for adjustment

        Returns:
            (success, message)
        """
        self.log_info(
            f"Manual stock adjustment",
            extra={"product_id": str(product_id), "new_stock": new_stock, "reason": reason}
        )

        # Delegate to existing inventory module
        success, msg = inventory.update_stock_manually(
            self.db,
            str(product_id),
            new_stock,
            reason
        )

        if success:
            self.log_info(f"Stock updated successfully", extra={"new_stock": new_stock})
        else:
            self.log_warning(f"Stock update failed: {msg}")

        return success, msg

    def get_product_stock(self, product_id: UUID) -> Optional[int]:
        """Get current stock level for a single product.

        Args:
            product_id: Product UUID

        Returns:
            Current stock level or None if product not found
        """
        product = self.db.query(models.Product).filter(
            models.Product.id == product_id
        ).first()

        if not product:
            return None

        return product.stock

    def is_in_stock(self, product_id: UUID) -> bool:
        """Simple boolean check: is product in stock?

        Args:
            product_id: Product UUID

        Returns:
            True if stock > 0
        """
        stock = self.get_product_stock(product_id)
        return stock is not None and stock > 0
