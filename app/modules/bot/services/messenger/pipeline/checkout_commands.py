"""Pipeline stages: checkout commands."""
from __future__ import annotations

import re
from decimal import Decimal


from app.shared import llm_cost_tracker
from app.modules.bot.repositories import conversation_session_repo
from app.modules.catalog.services import product_service
from app.modules.bot.services import tester_context
from app.modules.bot.services.ai import command_gate
from app.constants import OrderStatus
from app.modules.customers.services import order_lookup
from app.modules.pages.services import business_profile_service
from app.integrations import order_lookup_cache
from app.modules.bot.messages import msg

from ..cart import _code_prefix, _fill_codes, _get_cart, _save_cart, _fuzzy_match_cart_item, _format_wishlist_summary
from ..catalog import _load_business_settings
from ..formatting import _product_link_line, format_currency
from ..replies import _empty_cart_reply_for, _format_order_status_reply, _hint_after_cart_update, _payment_form_lines, short_stock_reply
from ..send import send_text_message, send_text_then_form
from app.shared.log_redact import mask_psid, summarize_text
from .common import _ORDER_CODE_RE, _PLACE_ORDER_RE, _WISHLIST_QTY_RE, _wq_backorder_on, logger


async def place_order_stage(ctx) -> bool:
    access_token = ctx.access_token
    db = ctx.db
    page = ctx.page
    page_id = ctx.page_id
    sender_psid = ctx.sender_psid
    text = ctx.text

    # "Place Order" — the only explicit trigger for the payment/order form.
    # The `ProductName (N)` syntax is now the only way to mutate the cart
    # (see Stage 0a below); the old "Add Wishlist" phrase handler was removed.
    if _PLACE_ORDER_RE.search(text or ""):
        llm_cost_tracker.set_path("intent:place_order")
        _po_row = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
        _po_cart = _get_cart(_po_row)
        _fill_codes(db, page_id, _po_cart)
        if not _po_cart:
            # Cart must be non-empty to place an order. Instead of a
            # dead-end error, re-serve the last shown product with a
            # copy-paste hint so the customer can add it in one tap.
            reply = _empty_cart_reply_for(_po_row)
            logger.info(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=place_order:empty reply={summarize_text(reply)}")
            await send_text_message(sender_psid, reply, page_id, access_token)
            return True
        # Build and send the payment form (same logic as checkout_intent below)
        biz = _load_business_settings(db, page_id)
        cod_on = bool(biz.get("cod_enabled"))
        methods = biz.get("accepted_payment_methods") or []
        delivery_charge_raw = biz.get("delivery_charge_default")
        delivery_charge = Decimal(str(delivery_charge_raw)) if delivery_charge_raw is not None else Decimal("0")
        _has_area_overrides = bool(biz.get("delivery_area_overrides"))
        _pending = order_lookup.find_recent_section_by_psid(db, page.id, sender_psid)
        _pending_reminder = ""
        if _pending is not None and _pending.status == OrderStatus.AWAITING_ADMIN_REVIEW:
            _pending_reminder = msg.get(
                "order.pending_reminder_prefix",
                status=_format_order_status_reply(_pending),
            )
        if not methods:
            reply = _pending_reminder + msg.get("order.no_methods")
        else:
            method_lines = "\n".join(
                f"• {(m.get('method') or '').capitalize() or 'Method'}: {m.get('number') or 'নম্বর নেই'}"
                for m in methods if isinstance(m, dict)
            )
            summary_lines: list[str] = [msg.get("cart.header")]
            product_total = Decimal("0")
            for _ci in _po_cart:
                _ci_price = Decimal(str(_ci.get("discount_price") or _ci.get("price") or 0))
                _ci_qty = int(_ci.get("qty") or 1)
                _ci_subtotal = _ci_price * _ci_qty
                product_total += _ci_subtotal
                _ci_line = f"পণ্য: {_code_prefix(_ci)}{_ci.get('product_name')} — ৳{format_currency(_ci_price)}"
                if _ci_qty > 1:
                    _ci_line += f" × {_ci_qty} = ৳{format_currency(_ci_subtotal)}"
                if _ci.get("is_preorder"):
                    _ci_line += " [PRE-ORDER]"
                _ci_line += _product_link_line(_ci)
                summary_lines.append(_ci_line)
            summary_lines.append("")
            _delivery_label = (
                msg.get("order.delivery_charge_area_variable", amount=format_currency(delivery_charge))
                if _has_area_overrides else f"৳{format_currency(delivery_charge)}"
            )
            _delivery_zones_text = ""
            if _has_area_overrides:
                _overrides = biz.get("delivery_area_overrides") or []
                _zone_lines = "\n".join(
                    f"  • {ov.get('area', '?')}: ৳{format_currency(ov.get('charge', 0))}"
                    for ov in _overrides if isinstance(ov, dict)
                )
                if _zone_lines:
                    _delivery_zones_text = msg.get("order.delivery_zones_block", lines=_zone_lines)
            if cod_on:
                payable_line = msg.get(
                    "order.payable_cod",
                    delivery_label=_delivery_label,
                    product_total=format_currency(product_total),
                )
            else:
                advance_amount = product_total + delivery_charge
                payable_line = msg.get(
                    "order.payable_no_cod",
                    advance_amount=format_currency(advance_amount),
                    product_total=format_currency(product_total),
                    delivery_label=_delivery_label,
                )
            _form_header, _form_body = _payment_form_lines(db, page.id, sender_psid)
            reply = (
                _pending_reminder
                + (("\n".join(summary_lines) + "\n") if summary_lines else "")
                + f"{payable_line}{_delivery_zones_text}\n\n"
                + msg.get("order.methods_intro") + "\n"
                + f"{method_lines}\n\n"
                + _form_header
            )
        logger.info(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=place_order reply={summarize_text(reply)}")
        # The order data first, then the form alone in its own message to copy whole.
        await send_text_then_form(sender_psid, reply, _form_body if methods else None, page_id, access_token)
        return True
    return False


def _moved_code(text: str | None) -> str | None:
    """An order code in the text (11 digits, valid check digit, not a phone number)."""
    from app.shared import order_code
    for candidate in _ORDER_CODE_RE.findall(text or ""):
        if order_code.is_valid_format(candidate) and not candidate.startswith("01"):
            return candidate
    return None


def _moved_reply(db, page, code: str) -> str:
    """The order left the system at the daily export (it is in the shop's records): send the shop's contact."""
    profile = business_profile_service.get_by_page_id(db, page.id)
    phone = profile.contact_phone if profile else None
    contact = msg.get("order.moved_contact_phone", contact_phone=phone) if phone else msg.get("order.moved_contact_page")
    return msg.get("order.moved_to_shop", order_code=code, contact=contact)


async def order_code_stage(ctx) -> bool:
    access_token = ctx.access_token
    db = ctx.db
    page = ctx.page
    page_id = ctx.page_id
    sender_psid = ctx.sender_psid
    text = ctx.text
    if not command_gate.is_order_code_message(text):
        return False          # a code with words ("cancel order <code>") is for the AI

    # C1 — unified 11-digit lookup. Every \d{11} token is checked
    # against BOTH order_code and customer_phone/payment_phone in a
    # single query, scoped to (page, psid). Luhn no longer gates
    # input: an 11-digit phone won't Luhn-validate but IS a valid
    # lookup key. Redis-cached (5 min); invalidated on order create
    # and any status change.
    for _candidate in _ORDER_CODE_RE.findall(text or ""):
        _cached_reply = order_lookup_cache.get(page.id, sender_psid, _candidate)
        if _cached_reply is not None:
            llm_cost_tracker.set_path("intent:order_status_lookup:cache_hit")
            logger.info(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=order_status_lookup(cache) token={_candidate}")
            await send_text_message(sender_psid, _cached_reply, page_id, access_token)
            return True
        _order = order_lookup.find_section_by_code_or_phone(db, page.id, sender_psid, _candidate)
        if _order is not None:
            llm_cost_tracker.set_path("intent:order_status_lookup")
            reply = _format_order_status_reply(_order) + msg.get("order.status_lookup_suffix")
            order_lookup_cache.set_reply(page.id, sender_psid, _candidate, reply)
            logger.info(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=order_status_lookup order={_order.group.order_code} reply={summarize_text(reply)}")
            await send_text_message(sender_psid, reply, page_id, access_token)
            return True
    # An order code that is no longer here: it moved to the shop's records at the daily export.
    _code = _moved_code(text)
    if _code is not None:
        reply = _moved_reply(db, page, _code)
        llm_cost_tracker.set_path("intent:order_status_lookup:moved")
        logger.info(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=order_status_lookup:moved reply={summarize_text(reply)}")
        await send_text_message(sender_psid, reply, page_id, access_token)
        return True
    return False


async def cart_lines_stage(ctx) -> bool:
    access_token = ctx.access_token
    db = ctx.db
    page = ctx.page
    page_id = ctx.page_id
    sender_psid = ctx.sender_psid
    session_row = ctx.session_row
    text = ctx.text
    try:
        # No 11-digit token matched an order or phone — fall through so
        # a bare-digit message hits the digit guard (Section 14) with a
        # neutral prompt asking for a valid order id or phone number.

        # ── Stage 0a: Wishlist quantity update / add with qty ──────────────
        # Handles "ProductName (N)" before the LLM. Fires regardless of
        # whether the cart is empty so users can type "Item (5)" to both add
        # and set quantity in one step. Per-line matching lets a single
        # message update several items at once.
        _wq_cart = _get_cart(session_row)
        _wq_lines_matched: list[tuple[str, int]] = []
        for _wq_line in (text or "").strip().splitlines():
            _wq_m = _WISHLIST_QTY_RE.match(_wq_line.strip())
            if _wq_m:
                _wq_lines_matched.append((_wq_m.group(1).strip(), int(_wq_m.group(2))))

        if _wq_lines_matched:
            _wq_updates: list[tuple[dict, int]] = []
            _wq_adds: list[tuple[str, int]] = []
            for _wq_name, _wq_qty in _wq_lines_matched:
                _wq_item = _fuzzy_match_cart_item(_wq_cart, _wq_name) if _wq_cart else None
                if _wq_item:
                    _wq_updates.append((_wq_item, _wq_qty))
                elif _wq_qty > 0:
                    _wq_adds.append((_wq_name, _wq_qty))

            # If all matched lines are qty=0 and none are in cart, stop here
            if not _wq_updates and not _wq_adds and _wq_lines_matched:
                reply = msg.get("cart.not_in_cart")
                llm_cost_tracker.set_path("intent:wishlist_update:not_in_cart")
                logger.info(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=wishlist_update:not_in_cart reply={summarize_text(reply)}")
                await send_text_message(sender_psid, reply, page_id, access_token)
                return True

            _wq_did_something = False

            for _wq_item, _wq_qty in _wq_updates:
                _wq_id = _wq_item.get("id")
                if _wq_qty == 0:
                    _wq_cart = [c for c in _wq_cart if c.get("id") != _wq_id]
                else:
                    for c in _wq_cart:
                        if c.get("id") == _wq_id:
                            c["qty"] = _wq_qty
                            break
                _wq_did_something = True

            for _wq_name, _wq_qty in _wq_adds:
                # Cart adds must resolve to a real product on this page
                # by EXACT case-insensitive name. Any fuzzy tolerance
                # here means a customer typing a name we don't sell can
                # end up buying a similarly-named product — a fake
                # order. If the name doesn't match a live catalog row
                # exactly, we refuse and tell the customer.
                _wq_found = product_service.get_by_name_for_page(db, page.id, _wq_name)
                if _wq_found is None:
                    _wq_did_something = True
                    _wq_help = _hint_after_cart_update(_wq_cart[0]["product_name"]) if _wq_cart else ""
                    reply = msg.get("cart.not_found_hint", name=_wq_name, hint=_wq_help)
                    llm_cost_tracker.set_path("intent:wishlist_update:not_found")
                    logger.info(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=wishlist_update:not_found reply={summarize_text(reply)}")
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return True
                # N2 — stock 0 with backorder off never goes in the cart:
                # tell the customer it's stock out and add them to the
                # back-in-stock list. (Held products aren't found at all.)
                from app.modules.catalog.services import stock_service as _stock  # noqa: PLC0415
                _wq_state = _stock.classify_availability(_wq_found, _wq_backorder_on(db, page.id))
                if _wq_state == "out_of_stock":
                    if not tester_context.active():
                        _stock.record_ask(db, page.id, _wq_found.id, sender_psid)
                    reply = _stock.out_of_stock_reply()
                    llm_cost_tracker.set_path(f"intent:wishlist_update:{_wq_state}")
                    logger.info(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=wishlist_update:{_wq_state} reply={summarize_text(reply)}")
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return True
                _existing_in_cart = next(
                    (c for c in _wq_cart if c.get("id") == str(_wq_found.id)), None
                )
                if _existing_in_cart:
                    _existing_in_cart["qty"] = _wq_qty
                else:
                    # Numeric columns come back as Decimal; coerce to
                    # float so the cart survives JSONB serialization.
                    _wq_cart.append({
                        "id": str(_wq_found.id),
                        "product_name": _wq_found.product_name,
                        "price": float(_wq_found.price) if _wq_found.price is not None else None,
                        "discount_price": float(_wq_found.discount_price) if _wq_found.discount_price is not None else None,
                        "qty": _wq_qty,
                        "post_link": _wq_found.post_link,
                        "category": _wq_found.category,
                    })
                _wq_did_something = True

            if _wq_did_something:
                # Preorder-awareness: for each cart line, check current stock.
                # All-or-nothing rule: qty>available + backorder ON → whole
                # line is preorder (tag it); qty>available + backorder OFF →
                # refuse and drop the offending qty change entirely.
                _wq_bp = business_profile_service.get_by_page_id(db, page.id)
                _wq_back_on = bool(_wq_bp and _wq_bp.backorder_enabled)
                _wq_back_days = int(getattr(_wq_bp, "backorder_extra_days", 0) or 0) if _wq_bp else 0
                from app.modules.customers.services import inventory as _wq_inv  # noqa: PLC0415
                _wq_preorder_notes: list[str] = []
                _wq_refuse: tuple[str, int, int] | None = None
                for _c in _wq_cart:
                    _c["is_preorder"] = False
                    _c["preorder_days"] = 0
                    _c_pid = _c.get("id")
                    _c_qty = int(_c.get("qty") or 0)
                    if not _c_pid or _c_qty <= 0:
                        continue
                    _c_prod = _wq_inv.get_product(db, _c_pid)
                    if not _c_prod:
                        continue
                    _c_stock = max(0, int(_c_prod.stock or 0))
                    if _c_qty <= _c_stock:
                        continue
                    if not _wq_back_on:
                        _wq_refuse = (_c.get("product_name") or "", _c_stock, _c_qty)
                        break
                    _c["is_preorder"] = True
                    _c["preorder_days"] = _wq_back_days
                    _wq_preorder_notes.append(msg.get(
                        "stock.cart_preorder_note",
                        product=_c.get("product_name") or "",
                        requested=_c_qty,
                        days=_wq_back_days,
                    ))
                if _wq_refuse is not None:
                    reply = short_stock_reply(_wq_refuse[0], _wq_refuse[1])
                    llm_cost_tracker.set_path("intent:wishlist_update:refuse_short")
                    logger.info(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=wishlist_update:refuse_short reply={summarize_text(reply)}")
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return True
                session_row = _save_cart(
                    db, session_row, _wq_cart,
                    psid=sender_psid, page_id=page.id,
                )
                if _wq_cart:
                    reply = msg.get(
                        "cart.updated_summary",
                        count=len(_wq_cart),
                        summary=_format_wishlist_summary(_wq_cart),
                        hint=_hint_after_cart_update(_wq_cart[0]["product_name"]),
                    )
                    if _wq_preorder_notes:
                        reply = "\n".join(_wq_preorder_notes) + "\n\n" + reply
                else:
                    reply = msg.get("cart.item_removed")
                llm_cost_tracker.set_path("intent:wishlist_update")
                logger.info(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=wishlist_update reply={summarize_text(reply)}")
                await send_text_message(sender_psid, reply, page_id, access_token)
                return True
        return False
    finally:
        ctx.session_row = session_row


async def digits_guard_stage(ctx) -> bool:
    access_token = ctx.access_token
    page_id = ctx.page_id
    sender_psid = ctx.sender_psid
    text = ctx.text

    # ── Stage 0b: Pure-digit guard ─────────────────────────────────────
    # A message that is nothing but digits is a phone number or a typo —
    # not a purchase signal. Prevent it from hitting order_intent and
    # silently adding the last-shown product to the wishlist.
    if re.match(r'^\s*\d+\s*$', text or ""):
        reply = msg.get("order.digits_not_found") if len(re.sub(r"\D", "", text or "")) >= 11 else msg.get("order.digits_short")
        llm_cost_tracker.set_path("digits_only_guard")
        logger.info(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=digits_only_guard reply={summarize_text(reply)}")
        await send_text_message(sender_psid, reply, page_id, access_token)
        return True
    return False
