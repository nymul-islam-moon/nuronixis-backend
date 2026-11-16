"""Pipeline stages: order form."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy.exc import IntegrityError

from app import models
from app.shared import llm_cost_tracker
from app.modules.bot.repositories import conversation_session_repo
from app.modules.customers.services import flag_service, orders
from app.modules.bot.services import owner_notices, tester_context
from app.constants import OrderStatus
from app.modules.customers.services import order_lookup
from app.modules.pages.services import business_profile_service
from app.integrations import chat_memory, order_lookup_cache
from app.shared import order_code as order_code_util
from app.modules.bot.messages import msg

from ..cart import _get_cart, _save_cart, _clear_cart
from ..catalog import _load_business_settings
from ..form_builder import build_form_body
from ..formatting import format_currency
from ..replies import short_stock_reply
from ..send import send_text_message, send_text_then_form
from app.shared.log_redact import mask_psid, mask_tail
from .common import _MAX_INBOUND_MESSAGE_CHARS, _reprice_cart_lines, _unorderable_cart_lines, logger


async def text_guards_stage(ctx) -> bool:
    _has_form_signal = ctx._has_form_signal
    _parsed_form = ctx._parsed_form
    access_token = ctx.access_token
    db = ctx.db
    page = ctx.page
    page_id = ctx.page_id
    sender_psid = ctx.sender_psid
    text = ctx.text
    try:

        # Recognize a filled-in checkout form BEFORE the chat-length gate.
        # The form's own field labels (Name:, Transaction ID:, জেলা:,
        # etc.) are ones we generate in form_builder.py, so this is an
        # exact-match check against our own vocabulary, not shape-
        # guessing — and it never reaches the LLM either way, so a real
        # form (which naturally exceeds 300 chars once address + payment
        # fields are filled in) must never be rejected as "too long".
        #
        # S8.M10 — payment-form reply parser. Runs BEFORE any intent
        # classification so a filled-in form isn't misclassified as
        # greeting / small talk. On a complete parse we materialise a
        # self-describing Order (S8.C6 shape) in status
        # `awaiting_admin_review` and ack the customer; on a partial
        # parse we resend the template with the missing fields called out.
        _parsed_form = orders.try_parse_order_form(text)
        _has_form_signal = orders.has_form_signal(_parsed_form)

        if not _has_form_signal and len(text) > _MAX_INBOUND_MESSAGE_CHARS:
            logger.warning(f"[GATE BLOCKED] page={page_id} psid={mask_psid(sender_psid)} reason=message_too_long len={len(text)}")
            llm_cost_tracker.set_path("gated:message_too_long")
            await send_text_message(sender_psid, msg.get("input.message_too_long"), page_id, access_token)
            return True

        if _has_form_signal and tester_context.active() and not page.tester_orders_allowed:
            # Bot Tester on a Page where test orders are off: never touch a real Page's orders or stock.
            tester_context.trace("order_form", blocked=True, reason="test orders are off for this page")
            await send_text_message(
                sender_psid,
                "[Bot Tester] Test orders are switched off for this page, so this order form was not "
                "processed. An admin can switch them on in Admin → Bot Tester.",
                page_id, access_token,
            )
            return True

        if _has_form_signal and flag_service.block_order_form(
            db, page.id, sender_psid,
            [_parsed_form.get("phone"), _parsed_form.get("payment_phone")], _parsed_form.get("customer_name"),
        ):
            # The form uses a phone number of a flagged customer: no order, no
            # reply; this Messenger ID is flagged for the remaining days.
            logger.warning(f"[FLAG] order form with a flagged phone dropped psid={mask_psid(sender_psid)} page={page_id}")
            llm_cost_tracker.set_path("gated:flagged_phone")
            return True
        return False
    finally:
        ctx._has_form_signal = _has_form_signal
        ctx._parsed_form = _parsed_form


async def order_form_stage(ctx) -> bool:
    _has_form_signal = ctx._has_form_signal
    _parsed_form = ctx._parsed_form
    access_token = ctx.access_token
    db = ctx.db
    page = ctx.page
    page_id = ctx.page_id
    sender_psid = ctx.sender_psid

    if _has_form_signal:
        # Load per-page address field config; the parser's required
        # list + the re-emitted template both key off this so the
        # customer always sees the same shape they were asked to fill.
        _bp = business_profile_service.get_by_page_id(db, page.id)
        _addr_cfg = _bp.address_field_config if _bp else None
        _required = orders.required_form_fields(_addr_cfg)

        _labels = {}
        for _k in (
            "name", "contact_phone", "payment_method",
            "payment_phone", "transaction_id",
            "district", "upazila", "union_area", "post_code",
            "street_address", "landmark",
        ):
            _labels[_k] = msg.get(f"form.label.{_k}")
        _labels["customer_name"] = _labels.pop("name")
        _labels["phone"] = _labels.pop("contact_phone")

        _template = build_form_body(_addr_cfg)
        _form_after = None            # set when the reply is an error that re-sends the form: it goes as its own message
        missing = [k for k in _required if not _parsed_form.get(k)]
        bad_phones = orders.invalid_phone_fields(_parsed_form)
        bad_post_code = orders.invalid_post_code(_parsed_form)
        _bad_form_key = None
        if orders.invalid_payment_method(_parsed_form, _bp.accepted_payment_methods if _bp else None):
            _bad_form_key = "form.invalid_payment_method"
        elif orders.short_transaction_id(_parsed_form):
            _bad_form_key = "form.invalid_transaction_id"
        elif orders.invalid_district(_parsed_form):
            _bad_form_key = "form.invalid_district"
        elif _parsed_form.get("transaction_id") and order_lookup.txn_used_by_other(
            db, page.id, sender_psid, _parsed_form["transaction_id"],
        ):
            _bad_form_key = "form.transaction_used"
        if bad_phones:
            bad_str = ", ".join(_labels[k] for k in bad_phones)
            reply = msg.get("form.invalid_phone", fields=bad_str, template="").rstrip()
            _form_after = _template
            logger.warning(f"[S8.M10] Form invalid phones={bad_phones} psid={mask_psid(sender_psid)}")
        elif bad_post_code:
            reply = msg.get("form.invalid_post_code", template="").rstrip()
            _form_after = _template
        elif _bad_form_key:
            reply = msg.get(_bad_form_key, template="").rstrip()
            _form_after = _template
            logger.warning(f"[S8.M10] Form rejected {_bad_form_key} psid={mask_psid(sender_psid)}")
            logger.warning(f"[S8.M10] Form invalid post_code psid={mask_psid(sender_psid)}")
        elif missing:
            missing_str = ", ".join(_labels.get(k, k) for k in missing)
            reply = msg.get("form.missing_fields", fields=missing_str, template="").rstrip()
            _form_after = _template
            logger.warning(f"[S8.M10] Form incomplete missing={missing} psid={mask_psid(sender_psid)}")
        else:
            _txn = _parsed_form.get("transaction_id")
            # ── Payment-correction resubmit path ────────────────
            # If the customer has an OrderGroup with any section
            # sitting in awaiting_payment_correction (owner clicked
            # "Wrong Payment Data"), UPDATE the group's payment
            # fields and flip every awaiting_payment_correction
            # section back to awaiting_admin_review together.
            _pending_group = order_lookup.find_group_awaiting_payment_correction(db, page.id, sender_psid)
            if _pending_group is not None:
                _pending_group.payment_phone = _parsed_form.get("payment_phone")
                _pending_group.transaction_id = _txn
                _pending_group.payment_method = _parsed_form.get("payment_method")
                _pending_group.updated_at = datetime.utcnow()
                for _sec in _pending_group.sections:
                    if _sec.status == OrderStatus.AWAITING_PAYMENT_CORRECTION:
                        _sec.status = OrderStatus.AWAITING_ADMIN_REVIEW
                        _sec.updated_at = datetime.utcnow()
                db.commit()
                db.refresh(_pending_group)
                order_lookup_cache.invalidate_for_psid(page.id, sender_psid)
                reply = msg.get(
                    "payment.updated_confirmation",
                    order_code=_pending_group.order_code,
                )
                logger.info(
                    f"[PAYMENT-CORR] Group id={_pending_group.id} psid={mask_psid(sender_psid)} "
                    f"page={page.id} txn={mask_tail(_txn)} — updated, sections→awaiting_admin_review",
                )
                await send_text_message(sender_psid, reply, page_id, access_token)
                return True
            # S8.M1 — idempotency. Same (page, psid, txn) means the
            # customer resent the form; treat as already-received
            # instead of racing the DB unique constraint on
            # order_groups.
            existing_group = order_lookup.find_group_by_txn(db, page.id, sender_psid, _txn)
            if existing_group is not None:
                logger.info(
                    f"[S8.M1] Duplicate form reply group_id={existing_group.id} "
                    f"psid={mask_psid(sender_psid)} page={page.id} txn={mask_tail(_txn)} — "
                    f"acking as already-received",
                )
                reply = msg.get("order.already_received")
            else:
                biz = _load_business_settings(db, page_id)
                _composed_addr = orders.compose_address(_parsed_form)
                zone = orders.determine_delivery_zone(
                    biz.get("business_address"), _composed_addr,
                )

                # Order is always built from the wishlist cart. Empty
                # cart at this stage means the customer cleared items
                # between requesting the form and submitting it —
                # reject rather than fall back to last_search_results.
                _session_row_for_order = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
                _order_cart = _get_cart(_session_row_for_order)

                if not _order_cart:
                    reply = msg.get("cart.empty_on_form")
                    logger.warning(f"[S8.M10] Form submitted with empty cart psid={mask_psid(sender_psid)} — rejected")
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return True

                # Additive delivery: area override/default + weight tier.
                from app.modules.catalog.services import delivery_charge_service as _dcs  # noqa: PLC0415
                _dc = _dcs.compute_delivery_charge(biz, _order_cart, _composed_addr)
                charge = _dc["total"]

                # Stock reservation gate. When stock management is on,
                # decrement Product.stock under a row lock inside the
                # same transaction. Backorder-enabled short lines carry
                # a preorder_qty that becomes a SEPARATE preorder Order
                # per product; the customer's cart may thus produce one
                # primary awaiting_admin_review Order plus N preorder
                # Orders (one per backordered product).
                from app.modules.customers.services import inventory as _inv  # noqa: PLC0415
                _back_on = bool(_bp and _bp.backorder_enabled)

                # N2 — re-check every line right before ordering: the
                # product may have been rejected, deleted, put on hold
                # or sold out (backorder off) since it was added.
                _dropped = _unorderable_cart_lines(db, page.id, _order_cart, _back_on)
                if _dropped:
                    _kept = [c for c in _order_cart if c not in _dropped]
                    _save_cart(db, _session_row_for_order, _kept, psid=sender_psid, page_id=page.id)
                    reply = msg.get(
                        "stock.cart_item_dropped",
                        lines="\n".join(f"• {c.get('product_name') or '?'}" for c in _dropped),
                    )
                    if not _kept:
                        reply += "\n\n" + msg.get("cart.empty_on_form")
                    logger.warning(f"[STOCK] Dropped unorderable cart lines psid={sender_psid} page={page.id} n={len(_dropped)}")
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return True

                # S4 — price every line at the CURRENT product price.
                # If the owner changed a price since the item was
                # added, update the cart, show the new total and ask
                # the customer to resend the form instead of silently
                # ordering at either price.
                _price_changes = _reprice_cart_lines(db, page.id, _order_cart)
                if _price_changes:
                    _save_cart(db, _session_row_for_order, _order_cart, psid=sender_psid, page_id=page.id)
                    _new_total = sum(
                        Decimal(str(c.get("discount_price") or c.get("price") or 0)) * int(c.get("qty") or 1)
                        for c in _order_cart
                    )
                    reply = msg.get(
                        "cart.price_changed",
                        lines="\n".join(
                            f"• {name}: ৳{format_currency(old)} → ৳{format_currency(new)}"
                            for name, old, new in _price_changes
                        ),
                        total=format_currency(_new_total),
                    )
                    logger.info(f"[S4] Cart repriced before order psid={sender_psid} page={page.id} n={len(_price_changes)}")
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return True
                _normal_lines = []
                _preorder_lines = []
                try:
                    for _ci in _order_cart:
                        _ci_price = Decimal(str(_ci.get("discount_price") or _ci.get("price") or 0))
                        _pid = uuid.UUID(_ci["id"]) if _ci.get("id") else None
                        _qty = int(_ci.get("qty") or 1)
                        _pname = _ci.get("product_name") or "Unknown product"
                        if _pid is not None:
                            _n, _p = _inv.reserve_or_split(
                                db, _pid, _qty, backorder_enabled=_back_on,
                            )
                        else:
                            _n, _p = _qty, 0
                        if _n > 0:
                            _normal_lines.append((_pid, _pname, _ci_price, _n))
                        if _p > 0:
                            _preorder_lines.append((_pid, _pname, _ci_price, _p))
                except _inv.ShortStockError as _sse:
                    db.rollback()
                    logger.warning(
                        f"[STOCK] Short-stock refuse psid={mask_psid(sender_psid)} page={page.id} "
                        f"product={_sse.product_name!r} available={_sse.available} "
                        f"requested={_sse.requested}",
                    )
                    reply = short_stock_reply(_sse.product_name, _sse.available)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return True

                # Build one OrderGroup for the whole checkout, then
                # attach at most two Order sections underneath —
                # `normal` (in-stock items) and `preorder` (all
                # backordered items consolidated into one row).
                _normal_subtotal = sum(
                    price * qty for (_pid, _pname, price, qty) in _normal_lines
                )
                _preorder_subtotal = sum(
                    price * qty for (_pid, _pname, price, qty) in _preorder_lines
                )
                _group_subtotal = _normal_subtotal + _preorder_subtotal
                _group_total = _group_subtotal + Decimal(str(charge))
                _any_preorder = bool(_preorder_lines)
                _cleanup_at = datetime.utcnow() + timedelta(hours=24)
                _group_code = order_code_util.generate()

                group = models.OrderGroup(
                    page_id=page.id,
                    psid=sender_psid,
                    order_code=_group_code,
                    customer_name=_parsed_form.get("customer_name"),
                    customer_phone=_parsed_form.get("phone"),
                    district=_parsed_form.get("district"),
                    upazila=_parsed_form.get("upazila"),
                    union_area=_parsed_form.get("union_area"),
                    post_code=_parsed_form.get("post_code"),
                    street_address=_parsed_form.get("street_address"),
                    landmark=_parsed_form.get("landmark"),
                    subtotal=_group_subtotal,
                    delivery_zone=zone,
                    delivery_charge=Decimal(str(charge)),
                    total_price=_group_total,
                    transaction_id=_txn,
                    payment_phone=_parsed_form.get("payment_phone"),
                    payment_method=_parsed_form.get("payment_method"),
                    cleanup_at=_cleanup_at,
                )
                db.add(group)
                db.flush()

                # `normal` section — carries the delivery charge
                # when the cart is mixed. When the cart is 100%
                # preorder, delivery moves onto the preorder
                # section instead.
                primary_order = None
                if _normal_lines:
                    primary_order = models.Order(
                        page_id=page.id,
                        group_id=group.id,
                        section="normal",
                        total_price=_normal_subtotal + Decimal(str(charge)),
                        delivery_charge=Decimal(str(charge)),
                        status=OrderStatus.AWAITING_ADMIN_REVIEW,
                    )
                    db.add(primary_order)
                    db.flush()
                    for (_pid, _pname, _price, _qty) in _normal_lines:
                        db.add(models.OrderItem(
                            order_id=primary_order.id,
                            product_id=_pid,
                            product_name=_pname,
                            price=_price,
                            quantity=_qty,
                        ))

                if _preorder_lines:
                    _po_delivery = Decimal("0") if primary_order else Decimal(str(charge))
                    preorder_order = models.Order(
                        page_id=page.id,
                        group_id=group.id,
                        section="preorder",
                        total_price=_preorder_subtotal + _po_delivery,
                        delivery_charge=_po_delivery,
                        status=OrderStatus.PREORDER,
                    )
                    db.add(preorder_order)
                    db.flush()
                    if primary_order is None:
                        primary_order = preorder_order
                    for (_pid, _pname, _price, _qty) in _preorder_lines:
                        db.add(models.OrderItem(
                            order_id=preorder_order.id,
                            product_id=_pid,
                            product_name=_pname,
                            price=_price,
                            quantity=_qty,
                        ))

                try:
                    db.commit()
                except IntegrityError:
                    # S8.M1 — duplicate form-reply guard. The unique
                    # constraint on order_groups (page_id, psid,
                    # transaction_id) fires here.
                    db.rollback()
                    logger.warning(
                        f"[S8.M1] Race hit uq_order_groups_page_psid_txn "
                        f"psid={mask_psid(sender_psid)} page={page.id} txn={mask_tail(_txn)}",
                    )
                    reply = msg.get("order.already_received")
                else:
                    db.refresh(group)
                    _clear_cart(db, _session_row_for_order)
                    if _session_row_for_order is not None:
                        conversation_session_repo.clear_context(db, _session_row_for_order)
                        chat_memory.clear(page.id, sender_psid)
                    order_lookup_cache.invalidate_for_psid(page.id, sender_psid)
                    if not tester_context.active():          # a Bot Tester order is not news for the owner
                        owner_notices.new_order(db, page, group)
                    logger.info(
                        f"[S8.M10] OrderGroup created id={group.id} psid={mask_psid(sender_psid)} "
                        f"page={page.id} txn={mask_tail(_txn)} "
                        f"payment_phone={mask_tail(_parsed_form.get('payment_phone'))} charge={charge} "
                        f"normal={bool(_normal_lines)} preorder={_any_preorder}",
                    )
                    _cancel_contact_line = (
                        msg.get("order.cancel_contact_line", contact_phone=_bp.contact_phone)
                        if _bp and _bp.contact_phone else ""
                    )
                    reply = msg.get(
                        "order.confirmed_received",
                        order_code=group.order_code,
                        cancel_contact_line=_cancel_contact_line,
                    )
                    if _any_preorder:
                        reply = reply + "\n\n" + msg.get("stock.order_split_preorder_note")
                    tester_context.trace(
                        "order_created", order_code=group.order_code, total=float(group.total_price or 0),
                        sections=[{"section": sec.section, "status": sec.status,
                                   "items": [f"{it.product_name} x{it.quantity}" for it in sec.items]}
                                  for sec in group.sections],
                        note="a real order: the owner can approve it; it is removed with Delete all test data or after 24 hours",
                    )
        await send_text_then_form(sender_psid, reply, _form_after, page_id, access_token)
        return True
    return False
