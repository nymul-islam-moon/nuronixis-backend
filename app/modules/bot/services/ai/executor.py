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
from app.modules.bot.services import intent
from app.modules.bot.services.ai import handoff
from app.modules.bot.services.ai.decision import Decision
from app.modules.bot.services.messenger.cart import _format_wishlist_summary, _get_cart
from app.modules.bot.services.messenger.catalog import _get_catalog_summary
from app.modules.bot.services.messenger.formatting import backorder_context, group_line
from app.modules.bot.services.messenger.gates import _answer_business_info_query
from app.modules.bot.services.messenger.replies import (
    _format_order_status_reply,
    _hint_after_cart_update,
    _hint_choose,
    _reply_with_direct_product,
)
from app.modules.bot.services.messenger.send import send_text_message
from app.modules.bot.services import tester_context
from app.modules.catalog.services import product_service, stock_service, variant_service
from app.modules.customers.services import order_lookup
from app.shared import llm_cost_tracker
import logging

logger = logging.getLogger(__name__)

PLACE_ORDER_TEXT = "Place Order"


@dataclass
class Executed:
    bot_turn: str                      # short note of what the bot said, kept as chat context
    rewrite_text: str | None = None    # set when the message must continue through an existing command path


def _choose_hint(group: dict) -> str:
    """How to order from the list: the product's code or its name, plus an option and a quantity."""
    if not group.get("code"):
        return _hint_choose(group["product_name"])
    option = ", ".join(group["variants"][0]["attrs"].values())
    example = lambda first: " ".join(p for p in (first, option, "2") if p)      # noqa: E731
    return msg.get("hint.choose_code", example=example(f"P{group['code']}"), example_name=example(group["product_name"]))


async def execute(*, db, page, session_row, psid: str, page_id: str, access_token: str,
                  decision: Decision, products: dict[str, dict], text: str,
                  is_new_session: bool) -> Executed:
    """`products` maps id -> current product dict for the ids the decision chose."""
    action = decision.action
    say = decision.say
    llm_cost_tracker.set_path(f"ai:{action}")

    async def send(reply: str, turn: str | None = None, next_step: bool = False) -> Executed:
        if next_step:   # every reply that does not already carry a command ends with the next one to type
            reply += msg.get("next.with_cart" if _get_cart(session_row) else "next.no_cart")
        logger.info(f"[AI REPLY] to={psid[:6]}… action={action} reply_chars={len(reply)}")
        await send_text_message(psid, reply, page_id, access_token)
        return Executed(bot_turn=(turn or reply))

    chosen = [products[i] for i in decision.products if i in products]

    if action == "checkout_wish":
        # Starting an order is a fixed key, never a guess about loose words: tell the customer the key.
        return await send(msg.get("ai.place_order_hint"), "(asked to type Place Order)")

    if action in ("show_products", "product_detail"):
        if not chosen:
            return await send(msg.get("product.not_found_catalog", catalog_summary=_get_catalog_summary(db, page.id)),
                              "(product not found)", next_step=True)
        groups = variant_service.group_for_display(db, page.id, chosen)
        if len(chosen) == 1 and len(groups[0]["variants"]) == 1:
            await _reply_with_direct_product(
                db, page, psid, page_id, access_token, chosen[0],
                header=say or msg.get("header.found_yes"), log_tag="ai",
            )
            return Executed(bot_turn=f"{say} {chosen[0]['product_name']}".strip())
        names = "\n".join(
            f"- {group_line(g)}" + (f"\n  🔗 {g['post_link']}" if g.get("post_link") else "") for g in groups
        )
        reply = f"{say or msg.get('header.available_cheap')}\n{names}" + _choose_hint(groups[0])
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
                return await send(stock_service.out_of_stock_reply(), "(out of stock)", next_step=True)
            return await send(say or msg.get("ai.clarify_default"), say, next_step=True)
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
            return await send(msg.get("cart.empty_generic"), "(cart is empty)")   # asked what is in it: say it is empty
        reply = (say + "\n\n" if say else "") + _format_wishlist_summary(cart) + _hint_after_cart_update(cart[0]["product_name"])
        return await send(reply, say or "(showed the cart)")

    if action == "order_status":
        order = order_lookup.latest_order_section(db, page.id, psid)
        reply = _format_order_status_reply(order) if order is not None else msg.get("order.status_prompt")
        return await send(reply, "(order status)", next_step=True)

    if action == "shop_info":
        total, discounted = product_service.discount_summary(db, page.id)
        facts = {
            "discounts": {"products_with_a_discount": discounted, "products_in_total": total,
                          "note": "Every product shows its current discounted price when it has one."},
            "not_set_up": "opening hours, return and refund policy, exchange, warranty, authenticity guarantee, order cancellation",
            "contact_phone": page.business_profile.contact_phone if page.business_profile else None,
        }
        reply = await _answer_business_info_query(page, text, facts)
        return await send(reply, "(shop information)", next_step=True)

    if action in ("contact_page", "complaint"):
        # The bot only helps find products and place the order: cancel, return, refund, complaints and
        # anything else go to the page itself, by its contact number.
        phone = page.business_profile.contact_phone if page.business_profile else None
        if not phone:      # no number to call: an expert answers in the inbox instead
            await handoff.hand_over(db, page, psid, page_id, access_token, action, text)
            return Executed(bot_turn="(handed to an expert)")
        return await send(msg.get("contact.page_with_phone", contact_phone=phone), "(sent the page's contact number)",
                          next_step=True)

    def clean_block() -> str:
        """The clean business message: greeting, what the shop sells (from the business setup page, so the page
        owner changes it there), the page link, and the commands the customer can type next."""
        return msg.get("greeting.new_session", opener=msg.get("greeting.opener_default"),
                       catalog_summary=_get_catalog_summary(db, page.id))

    if action == "greeting":
        if is_new_session:
            return await send(clean_block(), "(greeted)")
        return await send(msg.get("greeting.followup"), "(greeted)", next_step=True)

    if action == "catalog_overview":
        return await send(_get_catalog_summary(db, page.id) + msg.get("catalog.overview_suffix"), "(what the shop sells)")

    if action == "identity_probe":
        # Neither "I am a person" nor "I am a bot": the customer is told we are here for the order, and an expert follows.
        await handoff.hand_over(db, page, psid, page_id, access_token, "identity_probe", text, "handoff.who")
        return Executed(bot_turn="(handed to an expert)")

    if action == "small_talk":
        kind = decision.kind or "chitchat"
        if kind == "chitchat":     # how are you, what are you doing, jokes: the clean business message once,
            if is_new_session:     # then the short follow-up, so repeated chit-chat does not repeat the whole block
                return await send(clean_block(), "(small talk: chitchat)")
            return await send(msg.get("greeting.followup"), "(small talk: chitchat)", next_step=True)
        return await send(msg.get(f"smalltalk.{kind}"), f"(small talk: {kind})", next_step=True)

    # ask_clarify (and anything unexpected): the AI's own question, or a neutral prompt.
    return await send(say or msg.get("ai.clarify_default"), say or "(asked what is meant)", next_step=True)
