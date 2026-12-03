"""Delivery-charge resolution.

Final charge = area_charge only.
- area_charge: delivery_area_overrides[matching by substring in address]
  or delivery_charge_default when no override matches.
"""
from __future__ import annotations

from decimal import Decimal


def _resolve_area_charge(biz: dict, composed_address: str) -> Decimal:
    default = biz.get("delivery_charge_default")
    charge = Decimal(str(default)) if default is not None else Decimal("0")
    address_lc = (composed_address or "").lower()
    for override in (biz.get("delivery_area_overrides") or []):
        area = (override.get("area") or "").strip().lower()
        if area and area in address_lc:
            v = override.get("charge")
            if v is not None:
                charge = Decimal(str(v))
            break
    return charge


def compute_delivery_charge(
    biz: dict, cart_items: list[dict], composed_address: str = ""
) -> dict:
    """Returns:
        {
          "area_charge": Decimal,
          "total": Decimal,
        }
    `cart_items` is accepted for signature stability with callers but is
    not consulted — delivery is address-only.
    """
    area = _resolve_area_charge(biz, composed_address)
    return {"area_charge": area, "total": area}
