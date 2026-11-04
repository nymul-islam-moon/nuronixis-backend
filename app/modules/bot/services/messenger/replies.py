from app import models
from app.shared import llm_cost_tracker
from app.integrations import top_selling_cache
from app.modules.bot.messages import msg
from app.modules.bot.repositories import conversation_session_repo
from app.modules.bot.services import intent
from app.modules.catalog.repositories import product_repo
from app.modules.customers.repositories import customer_checkout_info_repo

from .cart import _get_cart, _format_wishlist_summary
from .form_builder import build_form_body
from .formatting import backorder_context, format_currency
from .send import send_text_message
from app.modules.pages.repositories import business_profile_repo
from app.shared.log_redact import mask_psid, summarize_text
import logging

logger = logging.getLogger(__name__)


def _sort_choose_results(db, page_id, results: list[dict], limit: int = 5) -> tuple[list[dict], bool]:
    """D4 — pick the top `limit` results for a tier="choose" reply.

    If any of the candidate products has `sold_count > 0` (i.e. appears in
    the page's cached top-selling list), sort by (top-selling rank asc, price
    asc) and return `used_top_selling=True` so the caller renders the
    "🔥 best-sellers" header. Otherwise fall back to price-asc — same
    behavior as before D4, for pages with no confirmed sales yet.
    """
    if not results:
        return [], False

    ids = top_selling_cache.get(page_id)
    if ids is None:
        rows = product_repo.top_selling_for_page(db, page_id, limit=100)
        ids = [str(r.id) for r in rows if (r.sold_count or 0) > 0]
        top_selling_cache.set_ids(page_id, ids)

    def _price(p: dict) -> float:
        return float(p.get("discount_price") or p.get("price") or 0)

    rank = {pid: idx for idx, pid in enumerate(ids)}
    overlap = [p for p in results if str(p.get("id") or "") in rank]

    if overlap:
        sorted_hits = sorted(overlap, key=lambda p: (rank[str(p["id"])], _price(p)))
        # Fill remaining slots with non-selling matches by price
        remaining = sorted(
            (p for p in results if str(p.get("id") or "") not in rank),
            key=_price,
        )
        return (sorted_hits + remaining)[:limit], True

    return sorted(results, key=_price)[:limit], False


def _serialize_product(row) -> dict:
    """Common dict shape for a product row when we need to store it in
    last_search_results / cart and pass it to the reply builders."""
    return {
        "id": str(row.id),
        "product_name": row.product_name,
        "category": row.category,
        "price": float(row.price) if row.price is not None else None,
        "discount_price": float(row.discount_price) if row.discount_price is not None else None,
        "stock": row.stock or 0,
        "post_link": row.post_link,
    }


async def _reply_with_direct_product(
    db, page, sender_psid: str, page_id: str, access_token: str, p: dict, header: str, log_tag: str,
) -> None:
    """B1 — shared body for the two direct-resolver paths (URL and exact
    name). Sets last_search_results, checks the wishlist, and either surfaces
    the current cart state (avoids silent duplicate adds) or renders the
    product card. Sends the reply and returns."""
    llm_cost_tracker.set_path(f"intent:product_search:tier=found:{log_tag}")
    intent.get_or_update_session(db, sender_psid, page.id, "product_search")
    intent.set_last_search_results(db, sender_psid, page.id, [p])

    # Availability check — stock 0 with backorder off: tell the customer it's
    # stock out and put them on the back-in-stock list. With backorder on the
    # card below shows it as pre-order. (Held products never reach here: the
    # direct resolvers only return sellable products.)
    from app.modules.catalog.services import stock_service  # noqa: PLC0415
    _prod_row = db.query(models.Product).filter(models.Product.id == p["id"]).one_or_none()
    if _prod_row is not None:
        _avail = stock_service.classify_availability(_prod_row, backorder_context())
        if _avail == "out_of_stock":
            stock_service.record_ask(db, page.id, _prod_row.id, sender_psid)
            reply = stock_service.out_of_stock_reply()
            await send_text_message(sender_psid, reply, page_id, access_token)
            return

    _row = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
    _cart = _get_cart(_row)
    _existing = next((c for c in _cart if c.get("id") == p["id"]), None)
    if _existing:
        _qty = _existing.get("qty", 1)
        reply = msg.get(
            "cart.already_in_cart_summary",
            qty=_qty,
            count=len(_cart),
            summary=_format_wishlist_summary(_cart),
            hint=_hint_after_cart_update(_cart[0]["product_name"]),
        )
    else:
        reply = _product_card(p, header)
    logger.info(f"[REPLY] to={mask_psid(sender_psid)} intent=product_search:tier=found({log_tag}) reply={summarize_text(reply)}")
    await send_text_message(sender_psid, reply, page_id, access_token)


def _payment_form_lines(db, page_id, sender_psid: str) -> tuple[str, str]:
    """Build the payment form's header + body. Returning customers (any
    approved order in the past) see their saved name/phone/address/payer
    phone pre-filled; the header switches to a "review and confirm" tone.
    First-time customers see the original blank template with the standard
    "copy and fill" header. Transaction ID is always blank — it's per-order."""
    profile = business_profile_repo.get_by_page_id(db, page_id)
    address_config = profile.address_field_config if profile else None

    saved = (customer_checkout_info_repo.get_for_psid(db, page_id, sender_psid)
             if profile is None or profile.remember_customers else None)
    if saved is None:
        return msg.get("form.copy_header"), build_form_body(address_config)

    saved_dict = {
        "customer_name": saved.customer_name,
        "phone": saved.contact_phone,
        "payment_phone": saved.payment_phone,
        "district": saved.district,
        "upazila": saved.upazila,
        "union_area": saved.union_area,
        "post_code": saved.post_code,
        "street_address": saved.street_address,
        "landmark": saved.landmark,
    }
    return msg.get("form.saved_header"), build_form_body(address_config, saved=saved_dict)


def _empty_cart_reply_for(session_row) -> str:
    """Reply for any checkout-intent path when the cart is empty. If the
    customer just saw a single product (or the first of a shown list), re-
    emit that product card + add-to-cart hint — same template as the
    single-product search reply — so they can copy-paste the syntax. Falls
    back to a generic prompt when nothing has been shown yet."""
    last = _session_last_products(session_row)
    if not last:
        return msg.get("cart.empty_generic")
    p = last[0]
    return _product_card(p, msg.get("header.found_yes"))


def _format_order_status_reply(order) -> str:
    """Bangla reply summarizing an order's current state. Shared between the
    11-digit-code lookup and the keyword-based status inquiry paths so both
    surface the same shape to the customer."""
    try:
        status_bn = msg.get(f"order.status_labels.{order.status}")
    except KeyError:
        status_bn = order.status
    reject_line = ""
    if order.items:
        items_text = msg.get("order.items_header") + "\n" + "\n".join(
            f"  • {item.product_name} — ৳{format_currency(item.price)}"
            + (f" × {item.quantity}" if item.quantity and item.quantity > 1 else "")
            for item in order.items
        ) + "\n"
    else:
        items_text = ""
    return msg.get(
        "order.status_summary",
        order_code=order.group.order_code,
        items_text=items_text,
        status=status_bn,
        reject_line=reject_line,
        total=format_currency(order.total_price),
    )


# Product-name-driven hint helpers. The customer sees the actual product
# name they can copy-paste; no magic phrases.

def _product_card(p: dict, header: str) -> str:
    """Single-product reply. The add-to-cart hint is shown only when the
    product can be ordered (in stock, or pre-order is on)."""
    reply = _build_product_reply(p, header)
    if int(p.get("stock") or 0) > 0 or backorder_context():
        reply += _hint_add_single(p["product_name"])
    return reply


def _hint_add_single(product_name: str) -> str:
    return msg.get("hint.add_single", product_name=product_name)


def _hint_choose(example_product_name: str) -> str:
    return msg.get("hint.choose", example_product_name=example_product_name)


def _hint_after_cart_update(first_cart_item_name: str) -> str:
    return msg.get("hint.after_cart_update", first_cart_item_name=first_cart_item_name)


def short_stock_reply(product_name: str, available: int) -> str:
    """Customer reply when an order asks for more than is in stock. Phrased as an
    order limit so the exact stock count is never revealed."""
    if available <= 0:
        return msg.get("stock.order_short_none", product=product_name)
    return msg.get("stock.order_short_no_backorder", product=product_name, max_qty=available)


def _build_product_reply(p: dict, header: str) -> str:
    reply = f"{header}\n{p['product_name']}\n" + msg.get(
        "product.price_original", price=format_currency(p['price'])
    )
    if p.get("discount_price"):
        reply += msg.get("product.discount_line", price=format_currency(p['discount_price']))
    if p['stock'] > 0:
        stock_line = msg.get("product.stock_in")
    else:
        stock_line = msg.get("product.stock_preorder" if backorder_context() else "product.stock_out")
    reply += f"\n\n{stock_line}"
    if p.get("post_link"):
        reply += "\n\n" + msg.get("product.post_link_line", link=p['post_link'])
    return reply


def _session_last_products(session_row):
    return session_row.last_search_results if session_row and session_row.last_search_results else []
