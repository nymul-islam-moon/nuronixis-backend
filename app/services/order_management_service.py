"""Order Management Service - Order Lifecycle Management.

Encapsulates:
- Order listing (scoped to customer)
- Order confirmation (with optional stock deduction)
- Order rejection (spam/block with trust score impact)
- Order deletion

Used by customer and admin endpoints.
"""

from sqlalchemy.orm import Session
from typing import Optional, List, Dict, Any, Tuple
from uuid import UUID
from datetime import datetime

from app import models
from app.services.base_service import BaseService


class OrderManagementService(BaseService):
    """Manages order lifecycle: creation, confirmation, rejection, deletion."""

    def list_orders(
        self,
        customer_id: UUID,
        status_filter: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """List orders for a customer (scoped for privacy).

        Args:
            customer_id: Business customer UUID
            status_filter: Optional status to filter ("pending", "confirmed", "rejected", etc.)

        Returns:
            List of order dicts
        """
        self.log_info(
            f"Listing orders",
            extra={"customer_id": str(customer_id), "status_filter": status_filter}
        )

        query = self.db.query(models.Order).filter(
            models.Order.customer_id == customer_id
        )

        if status_filter:
            query = query.filter(models.Order.status == status_filter)

        orders = query.order_by(models.Order.created_at.desc()).all()

        return [self._serialize_order(order) for order in orders]

    def get_order(
        self,
        order_id: UUID,
        customer_id: UUID
    ) -> Optional[Dict[str, Any]]:
        """Get single order with ownership verification.

        Args:
            order_id: Order ID
            customer_id: Business customer UUID (for ownership check)

        Returns:
            Order dict or None if not found/not owned
        """
        order = self.db.query(models.Order).filter(
            models.Order.id == order_id,
            models.Order.customer_id == customer_id
        ).first()

        if not order:
            self.log_warning(
                f"Order not found or not owned",
                extra={"order_id": order_id, "customer_id": str(customer_id)}
            )
            return None

        return self._serialize_order(order)

    async def confirm_order(
        self,
        order_id: UUID,
        customer_id: UUID,
        should_deduct_stock: bool = True
    ) -> Dict[str, Any]:
        """Confirm order (pending → confirmed).

        Optionally deducts stock with transactional safety (pessimistic locking).

        Args:
            order_id: Order ID
            customer_id: Business customer UUID
            should_deduct_stock: Whether to deduct stock (depends on is_stock_management_active)

        Returns:
            Updated order dict

        Raises:
            HTTPException: If order not found, already confirmed, or stock deduction fails
        """
        order = self.db.query(models.Order).filter(
            models.Order.id == order_id,
            models.Order.customer_id == customer_id
        ).first()

        if not order:
            self.log_warning(f"Order not found", extra={"order_id": order_id})
            return None

        if order.status == "confirmed":
            self.log_warning(f"Order already confirmed", extra={"order_id": order_id})
            return self._serialize_order(order)

        self.log_info(f"Confirming order", extra={"order_id": order_id})

        try:
            # Optionally deduct stock (if enabled for this customer)
            if should_deduct_stock:
                from app.services.inventory_service import InventoryService
                inventory_service = InventoryService(self.db)

                # Extract items from order
                items = self._extract_order_items(order)

                if items:
                    success, messages, failed_idx = inventory_service.validate_and_deduct_batch(items)

                    if not success:
                        self.log_error(
                            f"Stock deduction failed",
                            extra={"order_id": order_id, "failed_idx": failed_idx, "messages": messages}
                        )
                        self.db.rollback()
                        raise Exception(f"Stock deduction failed at item {failed_idx}: {messages[failed_idx] if messages else 'unknown'}")

            # Update order status
            order.status = "confirmed"
            order.updated_at = datetime.utcnow()
            self.db.commit()

            self.log_info(f"Order confirmed successfully", extra={"order_id": order_id})
            return self._serialize_order(order)

        except Exception as e:
            self.db.rollback()
            self.log_error(f"Order confirmation failed", exc=e, extra={"order_id": order_id})
            raise

    def reject_order(
        self,
        order_id: UUID,
        customer_id: UUID,
        reason: str = "user_requested"
    ) -> Dict[str, Any]:
        """Reject order (pending → rejected).

        Impacts customer's trust score if reason is "spam".

        Args:
            order_id: Order ID
            customer_id: Business customer UUID
            reason: Rejection reason ("user_requested", "spam", "out_of_stock", etc.)

        Returns:
            Updated order dict
        """
        order = self.db.query(models.Order).filter(
            models.Order.id == order_id,
            models.Order.customer_id == customer_id
        ).first()

        if not order:
            self.log_warning(f"Order not found", extra={"order_id": order_id})
            return None

        if order.status != "pending":
            self.log_warning(f"Cannot reject non-pending order", extra={"order_id": order_id, "status": order.status})
            return self._serialize_order(order)

        self.log_info(f"Rejecting order", extra={"order_id": order_id, "reason": reason})

        order.status = "rejected"
        order.updated_at = datetime.utcnow()

        # If spam, dock trust score
        if reason == "spam" and order.customer_psid:
            profile = self.db.query(models.CustomerProfile).filter(
                models.CustomerProfile.psid == order.customer_psid,
                models.CustomerProfile.customer_id == customer_id
            ).first()

            if profile:
                profile.trust_score = max(profile.trust_score - 1.0, -10.0)
                self.log_info(f"Trust score reduced for spam", extra={"psid": order.customer_psid})

        self.db.commit()

        self.log_info(f"Order rejected successfully", extra={"order_id": order_id})
        return self._serialize_order(order)

    def delete_order(
        self,
        order_id: UUID,
        customer_id: UUID
    ) -> Dict[str, str]:
        """Permanently delete order (admin only).

        Args:
            order_id: Order ID
            customer_id: Business customer UUID

        Returns:
            {"status": "success", "deleted_order_id": order_id}
        """
        order = self.db.query(models.Order).filter(
            models.Order.id == order_id,
            models.Order.customer_id == customer_id
        ).first()

        if not order:
            self.log_warning(f"Order not found", extra={"order_id": order_id})
            return None

        self.log_info(f"Deleting order", extra={"order_id": order_id})

        self.db.delete(order)
        self.db.commit()

        return {"status": "success", "deleted_order_id": order_id}

    # ========== PRIVATE HELPERS ==========

    def _serialize_order(self, order: models.Order) -> Dict[str, Any]:
        """Convert order ORM object to dict."""
        return {
            "id": order.id,
            "customer_id": str(order.customer_id),
            "customer_psid": order.customer_psid,
            "status": order.status,
            "items": order.items or [],
            "total_price": float(order.total_price) if order.total_price else 0.0,
            "created_at": order.created_at.isoformat() if order.created_at else None,
            "updated_at": order.updated_at.isoformat() if order.updated_at else None,
        }

    def _extract_order_items(self, order: models.Order) -> List[Tuple[UUID, int]]:
        """Extract (product_id, quantity) from order items JSON.

        Args:
            order: Order ORM object

        Returns:
            List of (product_uuid, quantity) tuples
        """
        if not order.items:
            return []

        items = []
        for item in order.items:
            try:
                product_id = item.get("product_id")
                quantity = item.get("quantity", 1)
                if product_id:
                    items.append((UUID(product_id), int(quantity)))
            except (KeyError, ValueError, TypeError) as e:
                self.log_warning(f"Invalid order item format", extra={"item": item, "error": str(e)})

        return items
