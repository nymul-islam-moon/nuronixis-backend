"""Fixed answers about the shop (no AI writes them, so nothing can be made up).

The bot helps find products and take the order. About the shop it answers only:
  about      what the shop is and what it sells
  delivery   the delivery charge (and per-area charges, and how many days)
  payment    the payment methods and whether cash on delivery is possible
  discount   whether products have a discount now
Any other question about the shop (address, hours, phone, policies, ...) gets the Facebook Page link.
"""
from __future__ import annotations

from app.modules.bot.messages import msg
from app.modules.catalog.services import product_service

from .catalog import _get_catalog_summary, page_link
from .formatting import format_currency

TOPICS = ("delivery", "payment", "discount")


def visit_page(page) -> str:
    link = page_link(page)
    return msg.get("shop.visit_page", link=link) if link else msg.get("shop.visit_page_no_link")


def about(db, page) -> str:
    """Who the shop is: its name, then what it sells (the same answer as "what do you sell?")."""
    return shop_name_line(page) + _get_catalog_summary(db, page.id)


def shop_name_line(page) -> str:
    name = (getattr(page, "page_name", None) or "").strip()
    return msg.get("shop.about_named", name=name) if name else msg.get("shop.about")


def _delivery(bp) -> str:
    if bp is None or bp.delivery_charge_default is None:
        return msg.get("shop.delivery_not_set")
    line = msg.get("shop.delivery", charge=format_currency(bp.delivery_charge_default))
    areas = [a for a in (bp.delivery_area_overrides or []) if isinstance(a, dict) and a.get("area")]
    if areas:
        line += "".join(msg.get("shop.delivery_area", area=a["area"], charge=format_currency(a.get("charge") or 0))
                        for a in areas)
    if bp.max_delivery_days:
        line += msg.get("shop.delivery_days", days=bp.max_delivery_days)
    return line


def _payment(bp) -> str:
    methods = [str(m.get("method") or "").strip() for m in (bp.accepted_payment_methods or [])
               if isinstance(m, dict)] if bp else []
    methods = [m.capitalize() for m in methods if m]
    lines = [msg.get("shop.payment", methods=", ".join(methods)) if methods else msg.get("shop.payment_not_set")]
    lines.append(msg.get("shop.cod_yes" if bp is not None and bp.cod_enabled else "shop.cod_no"))
    return "\n".join(lines)


def _discount(db, page) -> str:
    _total, discounted = product_service.discount_summary(db, page.id)
    return msg.get("shop.discount_some", count=discounted) if discounted else msg.get("shop.discount_none")


def order_facts(db, page, topic: str | None) -> str:
    """Delivery, payment or discount facts from the shop's own data; without a topic, delivery and payment."""
    bp = page.business_profile
    parts = {"delivery": lambda: _delivery(bp), "payment": lambda: _payment(bp), "discount": lambda: _discount(db, page)}
    wanted = [topic] if topic in TOPICS else ["delivery", "payment"]
    return "\n\n".join(parts[t]() for t in wanted)        # the usual next-step line follows (no hint of our own)
