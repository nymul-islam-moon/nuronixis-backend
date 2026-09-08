from decimal import Decimal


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
        return f"৳{format_currency(p['discount_price'])} ~~৳{format_currency(p['price'])}~~ 🎉"
    return f"৳{format_currency(p['price'])}"


def _product_link_line(product) -> str:
    """Return a newline-indented link suffix for a product row emitted in a
    list, or an empty string if there's no link. Works with either a dict
    (from the session cart / last_search_results) or an ORM Product row.
    Kept in one place so every list keeps the same visual style — an
    indented 🔗 line right under the product line."""
    link = None
    if isinstance(product, dict):
        link = product.get("post_link")
    else:
        link = getattr(product, "post_link", None)
    return f"\n  🔗 {link}" if link else ""


def _format_charge(value) -> str:
    """Render a Numeric charge field for display — falls back to a "—" so a
    fresh business with unset settings still gets a readable form."""
    if value is None:
        return "—"
    return format_currency(value)
