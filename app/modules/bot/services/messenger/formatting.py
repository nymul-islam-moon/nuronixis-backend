from contextvars import ContextVar
from decimal import Decimal

from app.modules.bot.messages import msg

# Set once per inbound message (orchestrator) from the page's backorder flag,
# so every product line / card can say "stock out" vs "pre-order" for a
# stock-0 product without threading the flag through every reply builder.
_backorder_on: ContextVar[bool] = ContextVar("backorder_on", default=False)


def set_backorder_context(on: bool) -> None:
    _backorder_on.set(bool(on))


def backorder_context() -> bool:
    return _backorder_on.get()


def _stock_tag(p: dict) -> str:
    """Suffix for a stock-0 product in a list: pre-order when backorder is
    on, stock out otherwise. Empty when the product is in stock."""
    if int(p.get("stock") or 0) > 0:
        return ""
    return msg.get("product.list_tag_preorder" if _backorder_on.get() else "product.list_tag_stock_out")


def format_currency(value) -> str:
    """Render a price for a reply: whole amounts with no decimals (৳4992, not
    ৳4992.0), real fractional amounts with 2 decimals (৳49.50). Handles the
    Decimal/float inconsistency between how price and discount_price get
    parsed at upload time (see docs/MESSENGER_SEARCH_INTEGRATION.md) so both
    always render the same way here, regardless of what's in the DB."""
    if value is None:
        return "0"
    value = Decimal(str(value))
    if value == value.to_integral_value():
        return str(int(value))
    return f"{value:.2f}"


def _price_line(p: dict) -> str:
    """Return a single-line price display for a product in a list.
    Shows discounted price with strikethrough of original when a discount exists."""
    if p.get("discount_price"):
        return f"৳{format_currency(p['discount_price'])} ~~৳{format_currency(p['price'])}~~ 🎉{_stock_tag(p)}"
    return f"৳{format_currency(p['price'])}{_stock_tag(p)}"


def group_line(g: dict) -> str:
    """One line for a product group: `[P101] Miniket Rice - ৳75-370 (P1011 1kg, P1012 2kg · stock out, P1013 5kg)`;
    each option shows its own code when it has one.
    The code is in brackets so it stands apart from the name (Messenger shows plain text only, no bold); the
    customer can type it with or without them. A product with no variants shows its price like any other line."""
    code = f"[P{g['code']}] " if g.get("code") else ""
    variants = g["variants"]
    if len(variants) == 1 and not variants[0].get("attrs"):
        return f"{code}{g['product_name']} ({_price_line(variants[0])})"
    lo, hi = g["min_price"], g["max_price"]
    price = f"৳{format_currency(lo)}" if lo == hi else f"৳{format_currency(lo)}-{format_currency(hi)}"
    options = ", ".join((f"P{v['code']} " if v.get("code") else "") + ", ".join(v["attrs"].values()) + _stock_tag(v)
                        for v in variants)
    return f"{code}{g['product_name']} - {price} ({options})"


def _product_link_line(product) -> str:
    """Indented 🔗 suffix for a product listed in a bot reply, or empty string."""
    link = product.get("post_link") if isinstance(product, dict) else getattr(product, "post_link", None)
    return f"\n  🔗 {link}" if link else ""


def _format_charge(value) -> str:
    """Render a Numeric charge field for display — falls back to a "—" so a
    fresh business with unset settings still gets a readable form."""
    if value is None:
        return "—"
    return format_currency(value)
