"""Delivery-charge resolution.

Final charge = area_charge + weight_charge.
- area_charge: delivery_area_overrides[matching] or delivery_charge_default.
- weight_charge: tier lookup by total cart weight (in kg). Products with
  no `weight_grams` contribute zero weight — the order still pays the
  area component.
Empty `delivery_weight_tiers` → weight_charge = 0 (feature off).

Tier range semantics (half-open, exclusive upper bound):
  tier[0]        → 0 ≤ w < tier[0].max_kg
  tier[i]        → tier[i-1].max_kg ≤ w < tier[i].max_kg
  tier[last null] → w ≥ tier[prev].max_kg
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


def _resolve_weight_charge(biz: dict, cart_items: list[dict]) -> tuple[Decimal, Decimal]:
    """Returns (weight_charge, total_weight_kg). Both zero when no tiers
    configured or no cart item has weight."""
    tiers = biz.get("delivery_weight_tiers") or []
    if not tiers:
        return Decimal("0"), Decimal("0")

    total_grams = 0
    for item in cart_items:
        w = item.get("weight_grams")
        if not w:
            continue
        try:
            total_grams += int(w) * int(item.get("qty") or 1)
        except (TypeError, ValueError):
            continue

    if total_grams <= 0:
        return Decimal("0"), Decimal("0")

    total_kg = Decimal(total_grams) / Decimal(1000)
    # Sort tiers with null max last (catch-all top tier).
    sorted_tiers = sorted(
        tiers, key=lambda t: (t.get("max_kg") is None, t.get("max_kg") or 0)
    )
    for tier in sorted_tiers:
        max_kg = tier.get("max_kg")
        if max_kg is None or total_kg < Decimal(str(max_kg)):
            return Decimal(str(tier.get("charge") or 0)), total_kg
    # Shouldn't happen if a null-max catch-all exists; fall through to
    # last tier's charge as a safe default.
    return Decimal(str(sorted_tiers[-1].get("charge") or 0)), total_kg


def compute_delivery_charge(
    biz: dict, cart_items: list[dict], composed_address: str = ""
) -> dict:
    """Returns:
        {
          "area_charge": Decimal,
          "weight_charge": Decimal,
          "total_weight_kg": Decimal,
          "total": Decimal,
        }
    """
    area = _resolve_area_charge(biz, composed_address)
    weight, kg = _resolve_weight_charge(biz, cart_items)
    return {
        "area_charge": area,
        "weight_charge": weight,
        "total_weight_kg": kg,
        "total": area + weight,
    }
