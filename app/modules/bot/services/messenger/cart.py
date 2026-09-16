from datetime import datetime
from decimal import Decimal
from difflib import SequenceMatcher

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


def _wishlist_fuzzy_match(cart: list[dict], query: str, threshold: float = 0.75) -> dict | None:
    """C4 — return the cart item whose product_name best matches `query`
    (SequenceMatcher ratio ≥ threshold), or None. Substring match on the
    lowercased name short-circuits with the highest score."""
    if not cart or not query:
        return None
    from difflib import SequenceMatcher  # noqa: PLC0415
    q = query.strip().lower()
    best: tuple[float, dict] | None = None
    for item in cart:
        name = (item.get("product_name") or "").strip().lower()
        if not name:
            continue
        if q in name or name in q:
            score = 1.0
        else:
            score = SequenceMatcher(None, q, name).ratio()
        if score >= threshold and (best is None or score > best[0]):
            best = (score, item)
    return best[1] if best else None


def _fuzzy_match_cart_item(cart: list[dict], name: str, threshold: float = 0.75) -> dict | None:
    """Return the cart item whose product_name best matches `name`, or None.

    Tries exact match first (free), then substring containment, then
    SequenceMatcher ratio — so common cases never pay the ratio cost."""
    needle = name.strip().lower()
    best_item: dict | None = None
    best_ratio = 0.0
    for item in cart:
        haystack = (item.get("product_name") or "").lower()
        if haystack == needle:
            return item
        if needle in haystack or haystack in needle:
            return item
        ratio = SequenceMatcher(None, needle, haystack).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_item = item
    return best_item if best_ratio >= threshold else None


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
        "weight_grams": product.get("weight_grams"),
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
        line = f"• {item['product_name']} — ৳{format_currency(price)}"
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
