"""Constants and small helpers the pipeline stages share."""
import uuid
from decimal import Decimal


from app.modules.catalog.services import product_service
from app.modules.pages.services import business_profile_service

from app.modules.bot.services.ai import command_gate
import logging

logger = logging.getLogger(__name__)


# Phase 2 (subscription cost fix) — cap on inbound FREE-TEXT chat. This bot
# is choose-driven (product name / short phrase / selection), not free-text
# chat, so a legitimate non-form message is always well under this. The one
# structured exception is the checkout form (see _MAX_INBOUND_HARD_CHARS
# below) — form-shaped text is recognized via orders.has_form_signal() and
# exempted from this cap entirely, since it never reaches the LLM.
_MAX_INBOUND_MESSAGE_CHARS = 300

# Absolute ceiling applied to EVERY inbound message before any parsing, no
# exceptions — including form replies. This is the only thing standing
# between us and someone pasting megabytes of text; it costs one len()
# check and is sized generously above the largest real order form (long
# street address + landmark line) so it never rejects a genuine customer.
_MAX_INBOUND_HARD_CHARS = 3500

# Customer-facing order code — 11 numeric digits. Every candidate that matches
# this regex is Luhn-validated before we touch the DB (see order_code.py).
_ORDER_CODE_RE = command_gate.ORDER_CODE_RE

# Explicit trigger for the payment/order form. The customer reads the
# copy-paste prompt under every product reply and sends the phrase verbatim.
_PLACE_ORDER_RE = command_gate.PLACE_ORDER_RE
# Stage-0 wishlist quantity update: "ProductName (N)" — N is a non-negative integer.
# Matched per line so multi-line messages can update several items at once.
_WISHLIST_QTY_RE = command_gate.WISHLIST_QTY_RE


# S8.C6 — _handle_checkout_flow removed. The whole "collect Name/Phone/Address/
# Transaction ID one message at a time" flow depended on CustomerProfile fields.
# Replaced by the single-shot COD form in S8.M9-M12 (bot sends payment number +
# strict form template, customer replies with all fields at once, Order is
# created inline).




def _wq_backorder_on(db, page_id) -> bool:
    _bp = business_profile_service.get_by_page_id(db, page_id)
    return bool(_bp and _bp.backorder_enabled)


def _unorderable_cart_lines(db, page_id, cart: list[dict], backorder_on: bool) -> list[dict]:
    """N2 — cart lines whose product is gone, not live, on hold, or at
    stock 0 while backorder is off."""
    from app.modules.catalog.services import stock_service  # noqa: PLC0415
    bad = []
    for line in cart:
        raw_id = line.get("id")
        if not raw_id:
            continue
        try:
            prod = product_service.get_by_id_for_page(db, uuid.UUID(str(raw_id)), page_id)
        except ValueError:
            prod = None
        if (
            prod is None
            or prod.review_status != "live"
            or not stock_service.is_orderable(prod, backorder_on)
        ):
            bad.append(line)
    return bad


def _reprice_cart_lines(db, page_id, cart: list[dict]) -> list[tuple[str, Decimal, Decimal]]:
    """S4 — bring each cart line's price/discount_price up to the product's
    current values (mutates `cart`). Returns (name, old_effective,
    new_effective) for every line whose effective price changed."""
    changes = []
    for line in cart:
        raw_id = line.get("id")
        if not raw_id:
            continue
        try:
            prod = product_service.get_by_id_for_page(db, uuid.UUID(str(raw_id)), page_id)
        except ValueError:
            prod = None
        if prod is None:
            continue
        old_eff = Decimal(str(line.get("discount_price") or line.get("price") or 0))
        new_price = float(prod.price) if prod.price is not None else None
        new_disc = float(prod.discount_price) if prod.discount_price is not None else None
        new_eff = Decimal(str(new_disc or new_price or 0))
        line["price"] = new_price
        line["discount_price"] = new_disc
        if new_eff != old_eff:
            changes.append((line.get("product_name") or "?", old_eff, new_eff))
    return changes

__all__ = ['logger', '_MAX_INBOUND_MESSAGE_CHARS', '_MAX_INBOUND_HARD_CHARS', '_ORDER_CODE_RE', '_PLACE_ORDER_RE', '_WISHLIST_QTY_RE', '_wq_backorder_on', '_unorderable_cart_lines', '_reprice_cart_lines']
