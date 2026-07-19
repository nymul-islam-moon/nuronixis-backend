"""Settings Service - Business Configuration Management.

Encapsulates:
- Get business settings (delivery charges, payment methods, etc.)
- Update business settings
"""

from sqlalchemy.orm import Session
from typing import Dict, Any, Optional
from uuid import UUID

from app import models
from app.services.base_service import BaseService


class SettingsService(BaseService):
    """Manages business/delivery configuration."""

    def get_settings(self, customer_id: UUID) -> Dict[str, Any]:
        """Get business settings for a customer.

        Args:
            customer_id: Business customer UUID

        Returns:
            Settings dict with all configuration
        """
        customer = self.db.query(models.Customer).filter(
            models.Customer.id == customer_id
        ).first()

        if not customer:
            self.log_warning(f"Customer not found", extra={"customer_id": str(customer_id)})
            return None

        return {
            "customer_id": str(customer.id),
            "email": customer.email,
            "business_address": customer.business_address,
            "delivery_charge_inside": float(customer.delivery_charge_inside) if customer.delivery_charge_inside else 0.0,
            "delivery_charge_outside": float(customer.delivery_charge_outside) if customer.delivery_charge_outside else 0.0,
            "max_delivery_days": customer.max_delivery_days or 0,
            "payment_method": customer.payment_method,
            "payment_number": customer.payment_number,
            "is_stock_management_active": customer.is_stock_management_active,
            "created_at": customer.created_at.isoformat() if customer.created_at else None,
        }

    def update_settings(
        self,
        customer_id: UUID,
        data: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Update business settings (merge with existing).

        Args:
            customer_id: Business customer UUID
            data: Dict with fields to update

        Returns:
            Updated settings dict
        """
        customer = self.db.query(models.Customer).filter(
            models.Customer.id == customer_id
        ).first()

        if not customer:
            self.log_warning(f"Customer not found", extra={"customer_id": str(customer_id)})
            return None

        self.log_info(f"Updating settings", extra={"customer_id": str(customer_id)})

        # Merge update (only set fields that were provided)
        if "business_address" in data:
            customer.business_address = data["business_address"]
        if "delivery_charge_inside" in data:
            customer.delivery_charge_inside = data["delivery_charge_inside"]
        if "delivery_charge_outside" in data:
            customer.delivery_charge_outside = data["delivery_charge_outside"]
        if "max_delivery_days" in data:
            customer.max_delivery_days = data["max_delivery_days"]
        if "payment_method" in data:
            customer.payment_method = data["payment_method"]
        if "payment_number" in data:
            customer.payment_number = data["payment_number"]
        if "is_stock_management_active" in data:
            customer.is_stock_management_active = data["is_stock_management_active"]

        self.db.commit()

        self.log_info(f"Settings updated successfully", extra={"customer_id": str(customer_id)})

        return self.get_settings(customer_id)
