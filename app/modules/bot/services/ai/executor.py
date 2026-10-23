"""Carries out an AI decision with the existing, tested bot code.

The AI only chose WHAT to do. Every fact in a reply (names, prices, availability,
cart, order status, shop information) is built here from the database. The cart
and orders are never changed from this module: "add" becomes copy-ready
`Product name (qty)` lines the customer sends back, and "order now" is handed to
the existing Place Order path.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass

from app.modules.bot.messages import msg
from app.modules.bot.repositories import conversation_session_repo
from app.modules.bot.services import intent
from app.modules.bot.services.ai.decision import Decision
from app.modules.bot.services.messenger.cart import _format_wishlist_summary, _get_cart
from app.modules.bot.services.messenger.catalog import _get_catalog_summary
from app.modules.bot.services.messenger.formatting import _price_line, backorder_context
from app.modules.bot.services.messenger.gates import _answer_business_info_query
from app.modules.bot.services.messenger.replies import (
    _empty_cart_reply_for,
    _format_order_status_reply,
    _hint_after_cart_update,
    _hint_choose,
    _reply_with_direct_product,
)
from app.modules.bot.services.messenger.send import send_text_message
from app.modules.bot.services import tester_context
from app.modules.catalog.services import product_service, stock_service
from app.modules.customers.services import order_lookup
from app.shared import llm_cost_tracker

PLACE_ORDER_TEXT = "Place Order"


@dataclass
class Executed:
    bot_turn: str                      # short note of what the bot said, kept as chat context
    rewrite_text: str | None = None    # set when the message must continue through an existing command path


async def execute(*, db, page, session_row, psid: str, page_id: str, access_token: str,
                  decision: Decision, products: dict[str, dict], text: str,
                  is_new_session: bool) -> Executed:
    """`products` maps id -> current product dict for the ids the decision chose."""
    action = decision.action
    say = decision.say
    llm_cost_tracker.set_path(f"ai:{action}")

    async def send(reply: str, turn: str | None = None) -> Executed:
        print(f"[AI REPLY] to={psid[:6]}… action={action} reply_chars={len(reply)}", flush=True)
        await send_text_message(psid, reply, page_id, access_token)
        return Executed(bot_turn=(turn or reply))

    chosen = [products[i] for i in decision.products if i in products]

    if action == "checkout_wish":
        # Starting an order is a fixed key, never a guess about loose words: tell the customer the key.
        return await send(msg.get("ai.place_order_hint"), "(asked to type Place Order)")

    if action in ("show_products", "product_detail"):
        if not chosen:
            return await send(msg.get("product.not_found_catalog", catalog_summary=_get_catalog_summary(db, page.id)),
                              "(product not found)")
        if len(chosen) == 1:
            await _reply_with_direct_product(
                db, page, psid, page_id, access_token, chosen[0],
                header=(say if action == "product_detail" else None) or msg.get("header.found_yes"), log_tag="ai",
            )
            return Executed(bot_turn=f"{say} {chosen[0]['product_name']}".strip())
        names = "\n".join(
            f"- {p['product_name']} ({_price_line(p)})" + (f"\n  🔗 {p['post_link']}" if p.get("post_link") else "")
            for p in chosen
        )
        reply = f"{say or msg.get('header.available_cheap')}\n{names}" + _hint_choose(chosen[0]["product_name"])
        intent.set_last_search_results(db, psid, page.id, chosen)
        return await send(reply, f"{say} " + ", ".join(p["product_name"] for p in chosen))

    if action == "cart_hint":
        lines, blocked = [], []
        for h in decision.hint:
            p = products.get(h["product"])
            if p is None:
                continue
            if h["qty"] > 0 and int(p.get("stock") or 0) <= 0 and not backorder_context():
                blocked.append(p)
                continue
            lines.append(f"{p['product_name']} ({h['qty']})")
        if not lines:
            if blocked:
                if not tester_context.active():   # a dry run never writes real data
                    stock_service.record_ask(db, page.id, uuid.UUID(blocked[0]["id"]), psid)
                return await send(stock_service.out_of_stock_reply(), "(out of stock)")
            return await send(say or msg.get("ai.clarify_default"), say)
        removing = all(h["qty"] == 0 for h in decision.hint if h["product"] in products)
        reply = (say or msg.get("ai.cart_remove_hint" if removing else "ai.cart_copy_hint")) + "\n\n" + "\n".join(lines)
        # "2ta dao / ar ekta" next means THIS product: it becomes the most recently talked-about one.
        hinted = [products[h["product"]] for h in decision.hint if h["product"] in products
                  and h["qty"] > 0 and int(products[h["product"]].get("stock") or 0) > 0]
        if hinted:
            intent.set_last_search_results(db, psid, page.id, hinted)
        return await send(reply, f"{say} " + "; ".join(lines))

    if action == "show_cart":
        cart = _get_cart(session_row)
        if not cart:
            return await send(_empty_cart_reply_for(session_row), "(cart is empty)")
        reply = (say + "\n\n" if say else "") + _format_wishlist_summary(cart) + _hint_after_cart_update(cart[0]["product_name"])
        return await send(reply, say or "(showed the cart)")

    if action == "order_status":
        order = order_lookup.latest_order_section(db, page.id, psid)
        reply = _format_order_status_reply(order) if order is not None else msg.get("order.status_prompt")
        return await send(reply, "(order status)")

    if action == "shop_info":
        total, discounted = product_service.discount_summary(db, page.id)
        facts = {
            "discounts": {"products_with_a_discount": discounted, "products_in_total": total,
                          "note": "Every product shows its current discounted price when it has one."},
            "not_set_up": "return and refund policy, exchange, warranty, authenticity guarantee, order cancellation",
            "contact_phone": page.business_profile.contact_phone if page.business_profile else None,
        }
        reply = await _answer_business_info_query(page, text, facts)
        return await send(reply, "(shop information)")

    if action in ("contact_page", "complaint"):
        # The bot only helps find products and place the order: cancel, return, refund, complaints and
        # anything else go to the page itself, by its contact number.
        phone = page.business_profile.contact_phone if page.business_profile else None
        reply = (msg.get("contact.page_with_phone", contact_phone=phone) if phone else msg.get("contact.page_no_phone"))
        return await send(reply, "(sent the page's contact number)")

    if action == "greeting":
        if is_new_session:
            reply = msg.get("greeting.new_session", opener=say or msg.get("greeting.opener_default"),
                            catalog_summary=_get_catalog_summary(db, page.id))
        else:
            reply = say or msg.get("greeting.followup")
        return await send(reply, say or "(greeted)")

    if action == "catalog_overview":
        return await send(_get_catalog_summary(db, page.id) + msg.get("catalog.overview_suffix"), "(what the shop sells)")

    if action == "identity_probe":
        return await send(msg.get("identity.fallback"), "(identity answer)")

    if action == "small_talk":
        return await send(say or msg.get("greeting.small_talk"), say or "(small talk)")

    # ask_clarify (and anything unexpected): the AI's own question, or a neutral prompt.
    return await send(say or msg.get("ai.clarify_default"), say or "(asked what is meant)")
