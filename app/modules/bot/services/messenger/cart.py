from datetime import datetime
from decimal import Decimal

from sqlalchemy.orm.attributes import flag_modified

from app import models
from app.integrations import wishlist_cache
from app.modules.bot.repositories import conversation_session_repo

from .formatting import format_currency, _product_link_line


def _get_cart(session_row) -> list[dict]:
    """Return the active cart from session_context, or empty list."""
    if not session_row or not session_row.session_context:
        return []
    return list(session_row.session_context.get("cart") or [])


def _fill_codes(db, page_id, cart: list[dict]) -> None:
    """Each cart line keeps its product's short code (P111) and option ("25 bags"), so the cart shows the code like
    the search lists do and the hint can give the `P111 25 bags (qty)` example."""
    missing = [c.get("id") for c in cart if c.get("id") and (not c.get("code") or c.get("cv") != 2)]
    if not missing:
        return
    from app.modules.catalog.services import variant_service    # noqa: PLC0415 — keeps the bot ↔ catalog imports one-way
    details = variant_service.cart_details(db, page_id, missing)
    for c in cart:
        d = details.get(str(c.get("id")))
        if d:
            c["code"], c["option"], c["cv"] = d["code"], d["option"], 2    # cv 2: option codes (P1012)


def _code_prefix(item: dict) -> str:
    return f"[P{item['code']}] " if item.get("code") else ""


def _save_cart(db, session_row, cart: list[dict], *, psid: str = None, page_id=None):
    """Persist cart to session_context and mirror to Redis.

    If `session_row` is None, a new ConversationSession is created from
    `psid` + `page_id` — the wishlist-update path can arrive before any
    other handler has lazily created the row, and silently no-op'ing
    here loses the cart on every early message.

    Also bumps last_message_at so a customer who only interacts via cart
    commands ("Product (N)") keeps the session alive.

    Returns the persisted session_row so callers can reuse it.
    """
    if session_row is None:
        if not psid or page_id is None:
            raise ValueError("_save_cart: session_row is None and no psid/page_id fallback given")
        session_row = models.ConversationSession(
            psid=psid,
            page_id=page_id,
            last_message_at=datetime.utcnow(),
        )
        conversation_session_repo.add(db, session_row)
        db.flush()
    _fill_codes(db, session_row.page_id, cart)
    ctx = dict(session_row.session_context or {})
    ctx["cart"] = cart
    session_row.session_context = ctx
    flag_modified(session_row, "session_context")
    session_row.last_message_at = datetime.utcnow()
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    wishlist_cache.set_cart(session_row.page_id, session_row.psid, cart)
    return session_row


def _clear_cart(db, session_row) -> None:
    """Remove cart from session_context after order is placed. Also drops the
    Redis mirror — the cart is no longer pending, it became an order."""
    if not session_row or not session_row.session_context:
        return
    ctx = dict(session_row.session_context)
    ctx.pop("cart", None)
    session_row.session_context = ctx
    flag_modified(session_row, "session_context")
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    wishlist_cache.invalidate(session_row.page_id, session_row.psid)


def _wishlist_fuzzy_match(cart: list[dict], query: str) -> dict | None:
    """Return the cart item whose product_name is exactly `query`
    (case-insensitive, trimmed), or None. Used by the product-search
    path to short-circuit with an "already in cart" reply. Exact match
    only — variant products share long prefixes so any fuzzy tolerance
    misleads the customer about which variant is already saved."""
    if not cart or not query:
        return None
    q = query.strip().lower()
    for item in cart:
        name = (item.get("product_name") or "").strip().lower()
        if name and name == q:
            return item
    return None


def _fuzzy_match_cart_item(cart: list[dict], name: str) -> dict | None:
    """Return the cart item whose product_name is exactly `name`
    (case-insensitive, trimmed), or None. Fuzzy string matching is
    intentionally not used here: catalog names share prefixes and
    differ only by variant markers ("Rice - Miniket (1kg/L)" vs
    "Rice - Miniket (2kg/L)") — any tolerance would silently update
    the wrong item's quantity. Callers that don't find a match fall
    through to a catalog search which resolves the product ID and
    then de-dupes by ID."""
    needle = (name or "").strip().lower()
    if not needle:
        return None
    for item in cart:
        haystack = (item.get("product_name") or "").strip().lower()
        if haystack == needle:
            return item
    return None


def _cart_add_product(db, session_row, product: dict, qty: int = 1) -> tuple[list[dict], bool]:
    """Add a product to the session cart.

    Returns (cart, was_added). was_added=False means the item was already in
    the cart; qty is NOT incremented in that case — caller should prompt the
    customer to use the Wishlist Command Protocol to adjust quantity.
    """
    cart = _get_cart(session_row)
    existing_idx = next(
        (i for i, c in enumerate(cart) if c.get("id") == product.get("id")), None
    )
    if existing_idx is not None:
        _save_cart(db, session_row, cart)
        return cart, False
    cart.append({
        "id": product.get("id"),
        "product_name": product.get("product_name"),
        "price": product.get("price"),
        "discount_price": product.get("discount_price"),
        "qty": qty,
        "post_link": product.get("post_link"),
        "category": product.get("category"),
    })
    _save_cart(db, session_row, cart)
    return cart, True


def _format_wishlist_summary(cart: list[dict]) -> str:
    """One line per cart item with price and qty; total appended when >1 item."""
    lines = []
    total = Decimal("0")
    for item in cart:
        price = Decimal(str(item.get("discount_price") or item.get("price") or 0))
        qty = int(item.get("qty") or 1)
        subtotal = price * qty
        total += subtotal
        line = f"• {_code_prefix(item)}{item['product_name']} — ৳{format_currency(price)}"
        if qty > 1:
            line += f" × {qty} = ৳{format_currency(subtotal)}"
        if item.get("is_preorder"):
            line += " [PRE-ORDER]"
        line += _product_link_line(item)
        lines.append(line)
    summary = "\n".join(lines)
    if len(cart) > 1:
        summary += f"\n\nমোট: ৳{format_currency(total)}"
    return summary
