import re
import traceback
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from difflib import SequenceMatcher

from sqlalchemy.exc import IntegrityError

from app.core.database import SessionLocal
from app import models
from app.shared import llm_cost_tracker
from app.modules.catalog.services.search import cascade as search
from app.modules.bot.services import intent
from app.modules.bot.services import query_analyzer
from app.modules.bot.services import query_match
from app.modules.bot.repositories import conversation_session_repo
from app.modules.customers.services import flag_service, orders
from app.modules.pages.services import page_service
from app.modules.catalog.services import product_service
from app.modules.catalog.repositories import product_repo
from app.modules.catalog.services.price_extractor import extract_price_constraints
from app.modules.bot.services import conversation_logger, tester_context
from app.constants import OrderStatus
from app.modules.customers.repositories import orders_repo
from app.modules.pages.repositories import business_profile_repo
from app.integrations import order_lookup_cache, wishlist_cache
from app.shared import order_code as order_code_util
from app.modules.bot.messages import msg

from .cart import (
    _get_cart,
    _save_cart,
    _clear_cart,
    _fuzzy_match_cart_item,
    _wishlist_fuzzy_match,
    _format_wishlist_summary,
)
from .catalog import _collect_urls, _detect_target_category, _get_catalog_summary, _load_business_settings
from app.modules.bot.services.ai import command_gate, engine as ai_engine
from .form_builder import build_form_body
from .formatting import _price_line, _product_link_line, format_currency, set_backorder_context
from .gates import _answer_business_info_query, _gated_reply_for, _llm_gate_check
from .replies import (
    _build_product_reply,
    _empty_cart_reply_for,
    _format_order_status_reply,
    _hint_after_cart_update,
    _hint_choose,
    _payment_form_lines,
    _product_card,
    _reply_with_direct_product,
    _serialize_product,
    _session_last_products,
    _sort_choose_results,
    short_stock_reply,
)
from .send import send_text_message
from app.shared.log_redact import mask_psid, mask_tail, summarize_text, summarize_event


# Phase 2 (subscription cost fix) — cap on inbound FREE-TEXT chat. This bot
# is choose-driven (product name / short phrase / selection), not free-text
# chat, so a legitimate non-form message is always well under this. The one
# structured exception is the checkout form (see _MAX_INBOUND_HARD_CHARS
# below) — form-shaped text is recognized via orders.has_form_signal() and
# exempted from this cap entirely, since it never reaches the LLM.
_MAX_INBOUND_MESSAGE_CHARS = 300

# Absolute ceiling applied to EVERY inbound message before any parsing, no
# exceptions — including form replies. This is the only thing standing
# between us and someone pasting megabytes of text; it costs one len()
# check and is sized generously above the largest real order form (long
# street address + landmark line) so it never rejects a genuine customer.
_MAX_INBOUND_HARD_CHARS = 3500

# Customer-facing order code — 11 numeric digits. Every candidate that matches
# this regex is Luhn-validated before we touch the DB (see order_code.py).
_ORDER_CODE_RE = command_gate.ORDER_CODE_RE

# Explicit trigger for the payment/order form. The customer reads the
# copy-paste prompt under every product reply and sends the phrase verbatim.
_PLACE_ORDER_RE = command_gate.PLACE_ORDER_RE
# Stage-0 wishlist quantity update: "ProductName (N)" — N is a non-negative integer.
# Matched per line so multi-line messages can update several items at once.
_WISHLIST_QTY_RE = command_gate.WISHLIST_QTY_RE


# S8.C6 — _handle_checkout_flow removed. The whole "collect Name/Phone/Address/
# Transaction ID one message at a time" flow depended on CustomerProfile fields.
# Replaced by the single-shot COD form in S8.M9-M12 (bot sends payment number +
# strict form template, customer replies with all fields at once, Order is
# created inline).


async def process_messaging_event(event: dict, page_id: str):
    """Handle a single Messenger webhook event: media attachments, text
    (incl. test-bot commands and product search), or postbacks. Skips echoes
    of our own outgoing messages.

    Every reply is sent with the page/customer resolved from the DB via
    page_id — no .env fallback. A page_id with no matching Page row means the
    message came in on a page this platform doesn't have a customer for; it's
    logged and dropped rather than guessing which credentials to use."""
    print(f"[WEBHOOK EVENT] {summarize_event(event)}", flush=True)

    sender_psid = (event.get("sender") or {}).get("id")
    if not sender_psid:
        return

    message = event.get("message") or {}
    if message.get("is_echo"):
        return

    db = SessionLocal()
    _err_access_token = None
    try:
        page = page_service.get_page_by_meta_id(db, page_id)
        if not page:
            print(f"[WEBHOOK] Unregistered page_id={page_id} — message dropped", flush=True)
            return
        access_token = page.meta_page_access_token
        _err_access_token = access_token
        # Stock-0 products read as "pre-order" or "stock out" in every reply
        # for this message, depending on the page's backorder setting.
        set_backorder_context(_wq_backorder_on(db, page.id))

        llm_cost_tracker.start_event(
            customer_id=None,
            page_id=page_id,
            psid=sender_psid,
            inbound_text=message.get("text"),
            mid=message.get("mid"),
        )

        # The owner's flag, checked before anything else: a customer the Page owner
        # marked as a fake-order creator gets no automatic reply at all — no AI,
        # no credit. The owner answers by hand in the Page inbox.
        if not tester_context.active() and flag_service.is_flagged(db, page.id, sender_psid):
            print(f"[FLAG] dropped message from flagged customer psid={mask_psid(sender_psid)} page={page_id}", flush=True)
            llm_cost_tracker.set_path("gated:flagged")
            return

        # LLM pre-flight gate: check if LLM is enabled + subscription active.
        # If not, send a single canned Bangla reply and stop.
        if tester_context.active():
            gate_ok, gate_reason = True, "tester_dry_run"
            tester_context.trace("gates", skipped=True, note="Meta, LLM and subscription gates are not applied in a dry run")
        else:
            gate_ok, gate_reason = _llm_gate_check(db, page)
        if not gate_ok:
            print(f"[GATE BLOCKED] page={page_id} psid={mask_psid(sender_psid)} reason={gate_reason}", flush=True)
            llm_cost_tracker.set_path(f"gated:{gate_reason}")
            if gate_reason == "meta_disconnected":
                return  # no usable token — stay silent
            reply_text = _gated_reply_for(db, page, gate_reason)
            await send_text_message(sender_psid, reply_text, page_id, access_token)
            return

        # Absolute hard ceiling — applies to every inbound message, form or
        # not, before any parsing runs. This is the actual DoS backstop;
        # nothing past this point does a single regex scan or DB write.
        raw_text = message.get("text") or ""
        if len(raw_text) > _MAX_INBOUND_HARD_CHARS:
            print(f"[GATE BLOCKED] page={page_id} psid={mask_psid(sender_psid)} reason=message_too_long len={len(raw_text)}", flush=True)
            llm_cost_tracker.set_path("gated:message_too_long")
            await send_text_message(sender_psid, msg.get("input.message_too_long"), page_id, access_token)
            return

        # S8.C6 — CustomerProfile removed. Nothing to eager-create; the bot
        # keys everything on (page_id, psid) directly. Orders will snapshot
        # customer name / phone / address when the S8.M10 form parser lands.

        # URL-first short-circuit — Facebook wraps a shared post URL as a
        # link-preview attachment, so we need to try the URL lookup BEFORE
        # the attachment-redirect fires. Text URLs are also covered here so
        # the pure-text path benefits from the same "not found on this page"
        # reply instead of falling through to intent classification.
        _incoming_urls = _collect_urls(message)
        if _incoming_urls:
            for _url in _incoming_urls:
                _linked = product_repo.find_by_post_link_for_page(db, page.id, _url)
                if _linked is not None:
                    await _reply_with_direct_product(
                        db, page, sender_psid, page_id, access_token,
                        _serialize_product(_linked),
                        header=msg.get("header.url_matched"),
                        log_tag="url",
                    )
                    return

            # URL(s) present but no product matched → tell the customer their
            # link isn't in this page's catalog. Beats a generic "type it out"
            # redirect when we know exactly what they meant.
            llm_cost_tracker.set_path("intent:post_link_no_match")
            _page_reload = page_service.get_page(db, page.id)
            _catalog_url = None
            if _page_reload:
                _catalog_url = _page_reload.page_url or (
                    f"https://facebook.com/{_page_reload.meta_page_id}" if _page_reload.meta_page_id else None
                )
            reply = msg.get("product.link_not_found_base")
            if _catalog_url:
                reply += msg.get("product.link_not_found_catalog_suffix", url=_catalog_url)
            print(f"[REPLY] to={mask_psid(sender_psid)} intent=post_link_no_match urls={len(_incoming_urls)} reply={summarize_text(reply)}", flush=True)
            await send_text_message(sender_psid, reply, page_id, access_token)
            return

        # CASE A — incoming media attachment(s): no longer downloaded/stored,
        # every type gets the same polite text-redirect (cost-saving decision).
        # No intent to classify here, so no session write — just a read-only
        # language lookup for a PSID that already switched to English earlier.
        if message.get("attachments"):
            llm_cost_tracker.set_path("attachment_redirect")
            reply = msg.get("attachment.redirect")
            for attachment in message["attachments"]:
                att_type = attachment.get("type")
                print(f"[ATTACHMENT IGNORED] type={att_type} from={mask_psid(sender_psid)} — politely redirected, not processed", flush=True)
                print(f"[REPLY] to={mask_psid(sender_psid)} query={att_type!r} intent=attachment_redirect reply={summarize_text(reply)}", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
            return

        # CASE B — text (product search, follow-ups, business info)
        if message.get("text"):
            text = message["text"]
            if not tester_context.active():
                conversation_logger.log_inbound(page, sender_psid, text)
            session_row = conversation_session_repo.get_for_psid(db, sender_psid, page.id)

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
                print(f"[GATE BLOCKED] page={page_id} psid={mask_psid(sender_psid)} reason=message_too_long len={len(text)}", flush=True)
                llm_cost_tracker.set_path("gated:message_too_long")
                await send_text_message(sender_psid, msg.get("input.message_too_long"), page_id, access_token)
                return

            if _has_form_signal and tester_context.active() and not page.tester_orders_allowed:
                # Bot Tester on a Page where test orders are off: never touch a real Page's orders or stock.
                tester_context.trace("order_form", blocked=True, reason="test orders are off for this page")
                await send_text_message(
                    sender_psid,
                    "[Bot Tester] Test orders are switched off for this page, so this order form was not "
                    "processed. An admin can switch them on in Admin → Bot Tester.",
                    page_id, access_token,
                )
                return

            if _has_form_signal and flag_service.block_order_form(
                db, page.id, sender_psid,
                [_parsed_form.get("phone"), _parsed_form.get("payment_phone")], _parsed_form.get("customer_name"),
            ):
                # The form uses a phone number of a flagged customer: no order, no
                # reply; this Messenger ID is flagged for the remaining days.
                print(f"[FLAG] order form with a flagged phone dropped psid={mask_psid(sender_psid)} page={page_id}", flush=True)
                llm_cost_tracker.set_path("gated:flagged_phone")
                return

            if _has_form_signal:
                # Load per-page address field config; the parser's required
                # list + the re-emitted template both key off this so the
                # customer always sees the same shape they were asked to fill.
                _bp = business_profile_repo.get_by_page_id(db, page.id)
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
                missing = [k for k in _required if not _parsed_form.get(k)]
                bad_phones = orders.invalid_phone_fields(_parsed_form)
                bad_post_code = orders.invalid_post_code(_parsed_form)
                if bad_phones:
                    bad_str = ", ".join(_labels[k] for k in bad_phones)
                    reply = msg.get("form.invalid_phone", fields=bad_str, template=_template)
                    print(f"[S8.M10] Form invalid phones={bad_phones} psid={mask_psid(sender_psid)}", flush=True)
                elif bad_post_code:
                    reply = msg.get("form.invalid_post_code", template=_template)
                    print(f"[S8.M10] Form invalid post_code psid={mask_psid(sender_psid)}", flush=True)
                elif missing:
                    missing_str = ", ".join(_labels.get(k, k) for k in missing)
                    reply = msg.get("form.missing_fields", fields=missing_str, template=_template)
                    print(f"[S8.M10] Form incomplete missing={missing} psid={mask_psid(sender_psid)}", flush=True)
                else:
                    _txn = _parsed_form.get("transaction_id")
                    # ── Payment-correction resubmit path ────────────────
                    # If the customer has an OrderGroup with any section
                    # sitting in awaiting_payment_correction (owner clicked
                    # "Wrong Payment Data"), UPDATE the group's payment
                    # fields and flip every awaiting_payment_correction
                    # section back to awaiting_admin_review together.
                    _pending_group = (
                        db.query(models.OrderGroup)
                        .join(models.Order, models.Order.group_id == models.OrderGroup.id)
                        .filter(
                            models.OrderGroup.page_id == page.id,
                            models.OrderGroup.psid == sender_psid,
                            models.Order.status == OrderStatus.AWAITING_PAYMENT_CORRECTION,
                        )
                        .order_by(models.OrderGroup.created_at.desc())
                        .first()
                    )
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
                        print(
                            f"[PAYMENT-CORR] Group id={_pending_group.id} psid={mask_psid(sender_psid)} "
                            f"page={page.id} txn={mask_tail(_txn)} — updated, sections→awaiting_admin_review",
                            flush=True,
                        )
                        await send_text_message(sender_psid, reply, page_id, access_token)
                        return
                    # S8.M1 — idempotency. Same (page, psid, txn) means the
                    # customer resent the form; treat as already-received
                    # instead of racing the DB unique constraint on
                    # order_groups.
                    existing_group = (
                        db.query(models.OrderGroup)
                        .filter(
                            models.OrderGroup.page_id == page.id,
                            models.OrderGroup.psid == sender_psid,
                            models.OrderGroup.transaction_id == _txn,
                        )
                        .first()
                    )
                    if existing_group is not None:
                        print(
                            f"[S8.M1] Duplicate form reply group_id={existing_group.id} "
                            f"psid={mask_psid(sender_psid)} page={page.id} txn={mask_tail(_txn)} — "
                            f"acking as already-received",
                            flush=True,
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
                            print(f"[S8.M10] Form submitted with empty cart psid={mask_psid(sender_psid)} — rejected", flush=True)
                            await send_text_message(sender_psid, reply, page_id, access_token)
                            return

                        # Additive delivery: area override/default + weight tier.
                        from app.modules.catalog.services import delivery_charge_service as _dcs  # noqa: PLC0415
                        _dc = _dcs.compute_delivery_charge(biz, _order_cart, _composed_addr)
                        charge = _dc["total"]
                        _delivery = charge

                        _cart_subtotal = sum(
                            Decimal(str(ci.get("discount_price") or ci.get("price") or 0))
                            * int(ci.get("qty") or 1)
                            for ci in _order_cart
                        )
                        total = _cart_subtotal + _delivery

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
                            print(f"[STOCK] Dropped unorderable cart lines psid={sender_psid} page={page.id} n={len(_dropped)}", flush=True)
                            await send_text_message(sender_psid, reply, page_id, access_token)
                            return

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
                            print(f"[S4] Cart repriced before order psid={sender_psid} page={page.id} n={len(_price_changes)}", flush=True)
                            await send_text_message(sender_psid, reply, page_id, access_token)
                            return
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
                            print(
                                f"[STOCK] Short-stock refuse psid={mask_psid(sender_psid)} page={page.id} "
                                f"product={_sse.product_name!r} available={_sse.available} "
                                f"requested={_sse.requested}",
                                flush=True,
                            )
                            reply = short_stock_reply(_sse.product_name, _sse.available)
                            await send_text_message(sender_psid, reply, page_id, access_token)
                            return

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

                        from app.modules.customers.repositories import (  # noqa: PLC0415
                            customer_checkout_info_repo as _cci_repo,
                        )
                        _cci_repo.insert_if_absent_from_group(db, group, primary_order.id)

                        try:
                            db.commit()
                        except IntegrityError:
                            # S8.M1 — duplicate form-reply guard. The unique
                            # constraint on order_groups (page_id, psid,
                            # transaction_id) fires here.
                            db.rollback()
                            print(
                                f"[S8.M1] Race hit uq_order_groups_page_psid_txn "
                                f"psid={mask_psid(sender_psid)} page={page.id} txn={mask_tail(_txn)}",
                                flush=True,
                            )
                            reply = msg.get("order.already_received")
                        else:
                            db.refresh(group)
                            _clear_cart(db, _session_row_for_order)
                            if _session_row_for_order is not None:
                                conversation_session_repo.clear_context(db, _session_row_for_order)
                            order_lookup_cache.invalidate_for_psid(page.id, sender_psid)
                            print(
                                f"[S8.M10] OrderGroup created id={group.id} psid={mask_psid(sender_psid)} "
                                f"page={page.id} txn={mask_tail(_txn)} "
                                f"payment_phone={mask_tail(_parsed_form.get('payment_phone'))} charge={charge} "
                                f"normal={bool(_normal_lines)} preorder={_any_preorder}",
                                flush=True,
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
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            # B0 — direct exact-name resolver on the RAW customer text,
            # before the query analyzer ever touches it. Fixes a real bug:
            # the analyzer's job is to "clean up" vague queries (e.g. "red
            # saree size m" -> query="saree"), and for a catalog whose
            # naming convention is "Name - Variant (size/unit)" — this
            # page's products all look like "Apples - Fuji (2kg/L)" — the
            # analyzer has no structured home for the size/unit qualifier
            # and can strip it, occasionally down to almost nothing (seen
            # live: a customer typed a product name character-for-character
            # and the analyzer's rewrite embedded down to a single token,
            # so the search found nothing even though the product was live
            # on the page). Checking the raw text FIRST means a customer
            # who names a product exactly always gets it, regardless of
            # what any downstream rewrite would have done — the analyzer
            # only ever runs when this direct check misses. Same guard
            # rails as B1 below (single line, sane length) and the same
            # shared reply helper, so behavior (wishlist-first, session
            # update, log tag) is identical either way.
            _direct_needle_raw = (text or "").strip()
            if _direct_needle_raw and "\n" not in _direct_needle_raw and 3 <= len(_direct_needle_raw) <= 120:
                _direct_hit_raw = product_repo.get_by_name_for_page(db, page.id, _direct_needle_raw)
                if _direct_hit_raw is not None and _direct_hit_raw.review_status == "live":
                    await _reply_with_direct_product(
                        db, page, sender_psid, page_id, access_token,
                        _serialize_product(_direct_hit_raw),
                        header=msg.get("header.found_yes"),
                        log_tag="direct_name_raw",
                    )
                    return

            # AI engine (BOT_ENGINE=ai, or a Bot Tester run that asks for it).
            # System commands (Place Order, an order code, `Product name (qty)`
            # lines) go straight to the existing handlers below with no AI at all.
            # Every other free-text message gets ONE AI decision. If the AI is
            # unusable the message continues through the classic pipeline.
            _use_ai = ai_engine.engine_for() == "ai"
            _ai_fallback = False
            if _use_ai:
                _command = command_gate.system_command(text)
                tester_context.trace("command_gate", command=_command)
                if _command is None:
                    _ai = await ai_engine.handle(
                        db=db, page=page, session_row=session_row, psid=sender_psid,
                        page_id=page_id, access_token=access_token, text=text,
                    )
                    if _ai.replied:
                        return
                    if _ai.rewrite_text is not None:
                        text = _ai.rewrite_text          # e.g. "Place Order" for an order wish
                    else:
                        _ai_fallback = True
                    session_row = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
            _skip_classic_ai = _use_ai and not _ai_fallback

            # Query analyzer. Runs BEFORE follow-up matcher + intent classifier
            # on short messages that have session context. Returns a structured
            # routing decision:
            #   - action=reply → send the canned reply and return (greeting only)
            #   - action=order_status_prompt → serve status prompt and return
            #   - action=search → provide (query, attributes, min_price, max_price)
            #     for the cascade. Attributes flow into the new attribute-filter
            #     layer (Phase 2) enabling descriptor queries like "spicy" to
            #     match Sriracha / Kimchi / etc. without the word "spicy" in
            #     the product name.
            # Skip conditions inside `_should_analyze` (no session, no prior
            # context, ≥8 tokens) mean no LLM cost on trivial paths.
            _routing = (
                query_analyzer.passthrough(text) if _skip_classic_ai
                else await query_analyzer.analyze(db, page.id, session_row, text)
            )
            if _routing["action"] == "reply":
                llm_cost_tracker.set_path(_routing.get("log", "analyzer:reply"))
                print(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} {_routing.get('log')} reply={_routing['text']!r}", flush=True)
                await send_text_message(sender_psid, _routing["text"], page_id, access_token)
                return
            if _routing["action"] == "order_status_prompt":
                llm_cost_tracker.set_path("analyzer:order_status")
                reply = msg.get("order.status_prompt")
                print(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} analyzer:order_status reply={summarize_text(reply)}", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
                return
            text_for_search = _routing["query"]
            # A bare brand word ("ACI") must list every product of that brand. With
            # chat context the analyzer may rewrite it into the product the customer
            # just looked at ("ACI Aroma Chinigura Rice") and the reply narrows to
            # that one product — keep the word as typed.
            if _routing["action"] == "search" and text_for_search != text:
                _brand = query_match.brand_word(text)
                if _brand and query_match.is_brand_query(
                    _brand, product_service.product_names_containing_any(db, page.id, [_brand])
                ):
                    tester_context.trace("analyzer_override", reason="brand word kept as typed",
                                         analyzer_query=text_for_search, kept=text)
                    text_for_search = text
                    _routing = {**_routing, "query": text, "attributes": {}}
            tester_context.trace(
                "analyzer", raw=text, action=_routing.get("action"), query=text_for_search,
                attributes=_routing.get("attributes") or {}, vertical_hint=_routing.get("vertical_hint"),
                min_price=_routing.get("min_price"), max_price=_routing.get("max_price"),
                confidence=_routing.get("confidence"),
            )
            # Analyzer-extracted structured filters. Forwarded to the cascade
            # calls below; when analyzer didn't run (skip conditions),
            # extract_price_constraints in the main product_search branch still
            # covers price extraction from long messages.
            _analyzer_attrs = _routing.get("attributes") or {}
            _analyzer_min = _routing.get("min_price")
            _analyzer_max = _routing.get("max_price")
            _analyzer_vertical = _routing.get("vertical_hint")
            if text_for_search != text or _analyzer_attrs or _analyzer_min or _analyzer_max or _analyzer_vertical:
                print(
                    f"[ANALYZER] psid={mask_psid(sender_psid)} raw={summarize_text(text)} query={summarize_text(text_for_search)} "
                    f"vertical={_analyzer_vertical} attrs={_analyzer_attrs} "
                    f"price=({_analyzer_min},{_analyzer_max})",
                    flush=True,
                )

            # B1 — append the current inbound turn to session.recent_turns so
            # the NEXT message's rewriter has more context. Cap at last 3.
            # Appends only when a session row exists (created lazily by intent
            # classification on first message from a PSID).
            if session_row is not None:
                _turns = list(session_row.recent_turns or [])[-(conversation_session_repo.MAX_TURNS - 1):]
                _turns.append({"role": "user", "text": (text or "")[:400]})
                session_row.recent_turns = _turns
                try:
                    db.commit()
                except Exception:  # noqa: BLE001
                    db.rollback()

            # Checked FIRST, before any intent classification — session-specific context
            # (what was just shown to THIS customer), not a general language pattern.
            followup_result = (
                None if _skip_classic_ai
                else await intent.try_resolve_followup(db, sender_psid, page.id, text_for_search)
            )
            if followup_result:
                llm_cost_tracker.set_path("followup")
                intent.get_or_update_session(db, sender_psid, page.id, "product_search")
                p = followup_result["results"][0]
                reply = _build_product_reply(p, msg.get("header.found_yes"))
                # Deliberately do NOT overwrite last_search_results here — it must keep
                # holding the ORIGINAL multi-item list so a later "expensive" after "cheap"
                # still resolves against all the original options, not just the one just shown.
                print(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=followup reply={summarize_text(reply)}", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            # "Place Order" — the only explicit trigger for the payment/order form.
            # The `ProductName (N)` syntax is now the only way to mutate the cart
            # (see Stage 0a below); the old "Add Wishlist" phrase handler was removed.
            if _PLACE_ORDER_RE.search(text or ""):
                llm_cost_tracker.set_path("intent:place_order")
                _po_row = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
                _po_cart = _get_cart(_po_row)
                if not _po_cart:
                    # Cart must be non-empty to place an order. Instead of a
                    # dead-end error, re-serve the last shown product with a
                    # copy-paste hint so the customer can add it in one tap.
                    reply = _empty_cart_reply_for(_po_row)
                    print(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=place_order:empty reply={summarize_text(reply)}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return
                # Build and send the payment form (same logic as checkout_intent below)
                biz = _load_business_settings(db, page_id)
                cod_on = bool(biz.get("cod_enabled"))
                methods = biz.get("accepted_payment_methods") or []
                delivery_charge_raw = biz.get("delivery_charge_default")
                delivery_charge = Decimal(str(delivery_charge_raw)) if delivery_charge_raw is not None else Decimal("0")
                _has_area_overrides = bool(biz.get("delivery_area_overrides"))
                _pending = orders_repo.find_recent_section_by_psid(db, page.id, sender_psid)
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
                        _ci_line = f"পণ্য: {_ci.get('product_name')} — ৳{format_currency(_ci_price)}"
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
                        + f"{_form_header}\n\n"
                        + _form_body
                    )
                print(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=place_order reply={summarize_text(reply)}", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            # Budget follow-up: customer replies with ONLY a price/budget after seeing products.
            # E.g. "my budget is 400 taka" or "400 taka" after seeing a product list.
            # Skip if the message has product keywords (e.g. "tea between 400 to 500") —
            # those are fresh product searches and must go through normal intent classification.
            _price_followup = extract_price_constraints(text)
            _has_price = _price_followup["min_price"] is not None or _price_followup["max_price"] is not None
            _PRICE_NOISE = frozenset({
                "my", "our", "is", "are", "the", "i", "can", "a", "an", "do", "have",
                "budget", "price", "range", "taka", "tk", "টাকা", "বাজেট",
                "under", "below", "above", "over", "between", "around", "about",
                "within", "theke", "to", "and", "er", "থেকে", "নিচে", "মধ্যে", "উপরে",
            })
            _product_words = [
                w for w in re.sub(r"[^\w\s]", " ", text.lower()).split()
                if w not in _PRICE_NOISE
                and not re.fullmatch(r"[\d,]+(?:\.\d+)?", w)
                and len(w) > 2
            ]
            _is_pure_price_message = _has_price and not _product_words
            if _is_pure_price_message:
                _session_row_check = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
                _last_shown = _session_row_check.last_search_results if _session_row_check else None
                if _last_shown:
                    # Re-search using a query derived from the last shown product names
                    _last_names = " ".join(p["product_name"] for p in _last_shown[:3])
                    # Prefer analyzer-extracted price over the deterministic
                    # extractor when the analyzer ran and produced one.
                    if _analyzer_min is not None or _analyzer_max is not None:
                        _min_p, _max_p = _analyzer_min, _analyzer_max
                    else:
                        _min_p = _price_followup["min_price"]
                        _max_p = _price_followup["max_price"]
                    _bf_attrs = _analyzer_attrs if any(_analyzer_attrs.values()) else None
                    print(f"[BUDGET FOLLOWUP] re-searching derived_query={_last_names!r} min={_min_p} max={_max_p} attrs={_bf_attrs} vertical={_analyzer_vertical}", flush=True)
                    _budget_result = await search.search_products(
                        db, page.id, _last_names, limit=5,
                        min_price=_min_p, max_price=_max_p,
                        attributes=_bf_attrs,
                        vertical_hint=_analyzer_vertical,
                    )
                    intent.get_or_update_session(db, sender_psid, page.id, "product_search")

                    def _bl():
                        if _max_p and _min_p:
                            return f"৳{format_currency(_min_p)}–৳{format_currency(_max_p)}"
                        if _max_p:
                            return f"৳{format_currency(_max_p)}-এর মধ্যে"
                        return f"৳{format_currency(_min_p)}-এর উপরে"

                    bl = _bl()
                    if _budget_result["tier"] in ("found", "choose", "similar"):
                        if _budget_result["tier"] == "choose":
                            _bl_sorted, _bl_used_top = _sort_choose_results(db, page.id, _budget_result["results"], limit=5)
                            names = "\n".join(
                                f"- {p['product_name']} ({_price_line(p)})" + (f"\n  🔗 {p['post_link']}" if p.get("post_link") else "")
                                for p in _bl_sorted
                            )
                            _bl_header = msg.get("header.top_selling") if _bl_used_top else msg.get("header.budget_available", label=bl)
                            reply = f"{_bl_header}\n{names}" + _hint_choose(_bl_sorted[0]["product_name"])
                            intent.set_last_search_results(db, sender_psid, page.id, _bl_sorted)
                        else:
                            p = _budget_result["results"][0]
                            reply = _product_card(p, msg.get("header.budget_found", label=bl))
                            intent.set_last_search_results(db, sender_psid, page.id, _budget_result["results"])
                    else:
                        reply = msg.get("product.budget_none", label=bl)

                    print(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=budget_followup reply={summarize_text(reply)}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return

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
                    print(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=order_status_lookup(cache) token={_candidate}", flush=True)
                    await send_text_message(sender_psid, _cached_reply, page_id, access_token)
                    return
                _order = orders_repo.find_section_by_code_or_phone(db, page.id, sender_psid, _candidate)
                if _order is not None:
                    llm_cost_tracker.set_path("intent:order_status_lookup")
                    reply = _format_order_status_reply(_order) + msg.get("order.status_lookup_suffix")
                    order_lookup_cache.set_reply(page.id, sender_psid, _candidate, reply)
                    print(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=order_status_lookup order={_order.group.order_code} reply={summarize_text(reply)}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return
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
                    print(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=wishlist_update:not_in_cart reply={summarize_text(reply)}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return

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
                    _wq_found = product_repo.get_by_name_for_page(db, page.id, _wq_name)
                    if _wq_found is None:
                        _wq_did_something = True
                        _wq_help = _hint_after_cart_update(_wq_cart[0]["product_name"]) if _wq_cart else ""
                        reply = msg.get("cart.not_found_hint", name=_wq_name, hint=_wq_help)
                        llm_cost_tracker.set_path("intent:wishlist_update:not_found")
                        print(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=wishlist_update:not_found reply={summarize_text(reply)}", flush=True)
                        await send_text_message(sender_psid, reply, page_id, access_token)
                        return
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
                        print(f"[REPLY] to={sender_psid} query={text!r} intent=wishlist_update:{_wq_state} reply={reply!r}", flush=True)
                        await send_text_message(sender_psid, reply, page_id, access_token)
                        return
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
                    _wq_bp = business_profile_repo.get_by_page_id(db, page.id)
                    _wq_back_on = bool(_wq_bp and _wq_bp.backorder_enabled)
                    _wq_back_days = int(getattr(_wq_bp, "backorder_extra_days", 0) or 0) if _wq_bp else 0
                    from app.modules.customers.repositories import inventory_repo as _wq_inv_repo  # noqa: PLC0415
                    _wq_preorder_notes: list[str] = []
                    _wq_refuse: tuple[str, int, int] | None = None
                    for _c in _wq_cart:
                        _c["is_preorder"] = False
                        _c["preorder_days"] = 0
                        _c_pid = _c.get("id")
                        _c_qty = int(_c.get("qty") or 0)
                        if not _c_pid or _c_qty <= 0:
                            continue
                        _c_prod = _wq_inv_repo.get_product(db, _c_pid)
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
                        print(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=wishlist_update:refuse_short reply={summarize_text(reply)}", flush=True)
                        await send_text_message(sender_psid, reply, page_id, access_token)
                        return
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
                    print(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=wishlist_update reply={summarize_text(reply)}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return

            # ── Stage 0b: Pure-digit guard ─────────────────────────────────────
            # A message that is nothing but digits is a phone number or a typo —
            # not a purchase signal. Prevent it from hitting order_intent and
            # silently adding the last-shown product to the wishlist.
            if re.match(r'^\s*\d+\s*$', text or ""):
                reply = msg.get("order.digits_not_found")
                llm_cost_tracker.set_path("digits_only_guard")
                print(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=digits_only_guard reply={summarize_text(reply)}", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            # B1 — direct exact-name resolver. If the (possibly rewritten)
            # text is a single-line exact match for a live product on this
            # page, answer directly. Same shared code path the URL resolver
            # uses, so wishlist-first + last_search_results + session update
            # all behave identically. Skips LLM classification + cascade.
            _direct_needle = (text_for_search or "").strip()
            if _direct_needle and "\n" not in _direct_needle and 3 <= len(_direct_needle) <= 120:
                _direct_hit = product_repo.get_by_name_for_page(db, page.id, _direct_needle)
                if _direct_hit is not None and _direct_hit.review_status == "live":
                    await _reply_with_direct_product(
                        db, page, sender_psid, page_id, access_token,
                        _serialize_product(_direct_hit),
                        header=msg.get("header.found_yes"),
                        log_tag="direct_name",
                    )
                    return

            _recent_turns = list(session_row.recent_turns or []) if session_row else []
            intent_result = await intent.classify_intent(db, text_for_search, recent_turns=_recent_turns)

            # order_intent always demotes to product_search here — the cart
            # is only ever mutated by the `ProductName (N)` syntax (Section
            # 13), which is handled BEFORE intent classification. A message
            # the LLM reads as intent-to-buy ("i want to buy X") should show
            # the product card with hint text, not silently add to the cart.
            if intent_result["intent"] == "order_intent":
                _raw_query = intent_result.get("normalized_query") or text.strip("?! ").strip()
                intent_result = {"intent": "product_search", "normalized_query": _raw_query}

            llm_cost_tracker.set_path(f"intent:{intent_result['intent']}")
            tester_context.trace(
                "intent", intent=intent_result.get("intent"), normalized_query=intent_result.get("normalized_query"),
                source=intent_result.get("source"),
            )

            # S9.M3 — OpenAI circuit breaker fired. Serve the deterministic
            # Bangla "we're catching up" reply and short-circuit before any
            # downstream branch tries to make another LLM call. No session
            # update — the customer's message hasn't really been processed.
            if intent_result["intent"] == "system_backoff":
                reply = msg.get("system.backoff")
                print(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=system_backoff (circuit_open)", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            session_info = intent.get_or_update_session(
                db, sender_psid, page.id, intent_result["intent"]
            )

            if intent_result["intent"] == "greeting":
                if session_info["is_new_session"]:
                    catalog_summary = _get_catalog_summary(db, page.id)
                    opener = intent_result.get("cached_reply") or msg.get("greeting.opener_default")
                    reply = msg.get(
                        "greeting.new_session",
                        opener=opener,
                        catalog_summary=catalog_summary,
                    )
                else:
                    reply = msg.get("greeting.followup")

            elif intent_result["intent"] == "identity_probe":
                reply = intent_result.get("cached_reply") or msg.get("identity.fallback")

            elif intent_result["intent"] == "business_info":
                reply = await _answer_business_info_query(page, text)

            elif intent_result["intent"] == "catalog_overview":
                catalog_summary = _get_catalog_summary(db, page.id)
                reply = catalog_summary + msg.get("catalog.overview_suffix")

            elif intent_result["intent"] == "complaint":
                reply = intent_result.get("cached_reply") or msg.get("complaint.fallback")

            elif intent_result["intent"] == "order_status_inquiry":
                reply = msg.get("order.status_prompt")

            elif intent_result["intent"] == "show_previous":
                _sp_row = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
                _sp_results = _session_last_products(_sp_row)
                if not _sp_results:
                    reply = msg.get("product.no_previous")
                elif len(_sp_results) == 1:
                    reply = _build_product_reply(_sp_results[0], msg.get("product.previous_single_header"))
                else:
                    names = "\n".join(
                        f"- {p['product_name']} ({_price_line(p)})" + (f"\n  🔗 {p['post_link']}" if p.get("post_link") else "")
                        for p in _sp_results
                    )
                    reply = msg.get("product.previous_list", names=names)

            elif intent_result["intent"] == "unrecognized":
                catalog_summary = _get_catalog_summary(db, page.id)
                reply = msg.get("product.unrecognized", catalog_summary=catalog_summary)

            elif intent_result["intent"] == "checkout_intent":
                # checkout_intent (e.g. "checkout korbo") → same as "Place Order".
                _pending = orders_repo.find_recent_section_by_psid(db, page.id, sender_psid)
                _pending_reminder = ""
                if _pending is not None and _pending.status == OrderStatus.AWAITING_ADMIN_REVIEW:
                    _pending_reminder = msg.get(
                        "order.pending_reminder_prefix",
                        status=_format_order_status_reply(_pending),
                    )
                biz = _load_business_settings(db, page_id)
                cod_on = bool(biz.get("cod_enabled"))
                methods = biz.get("accepted_payment_methods") or []
                delivery_charge_raw = biz.get("delivery_charge_default")
                delivery_charge = Decimal(str(delivery_charge_raw)) if delivery_charge_raw is not None else Decimal("0")
                _has_area_overrides = bool(biz.get("delivery_area_overrides"))
                session_row = conversation_session_repo.get_for_psid(db, sender_psid, page.id)
                _checkout_cart = _get_cart(session_row)

                if not _checkout_cart:
                    # Strict: no fallback to last_search_results. Same nudge as
                    # "Place Order" — re-serve the last shown product with an
                    # add-to-cart hint when we have one.
                    reply = _empty_cart_reply_for(session_row)
                    print(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=checkout_intent:empty reply={summarize_text(reply)}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return

                if not methods:
                    reply = _pending_reminder + msg.get("order.no_methods")
                else:
                    method_lines = "\n".join(
                        f"• {(m.get('method') or '').capitalize() or 'Method'}: {m.get('number') or 'নম্বর নেই'}"
                        for m in methods if isinstance(m, dict)
                    )
                    summary_lines: list[str] = [msg.get("cart.header")]
                    product_total = Decimal("0")
                    for _ci in _checkout_cart:
                        _ci_price = Decimal(str(_ci.get("discount_price") or _ci.get("price") or 0))
                        _ci_qty = int(_ci.get("qty") or 1)
                        _ci_subtotal = _ci_price * _ci_qty
                        product_total += _ci_subtotal
                        _ci_line = f"পণ্য: {_ci.get('product_name')} — ৳{format_currency(_ci_price)}"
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
                        + f"{_form_header}\n\n"
                        + _form_body
                    )
                print(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=checkout_intent cod={cod_on} reply={summarize_text(reply)}", flush=True)
                await send_text_message(sender_psid, reply, page_id, access_token)
                return

            else:  # product_search
                search_query = intent_result["normalized_query"]

                # C4 — wishlist-first check. If the query fuzzy-matches an
                # item already in the customer's cart, tell them so instead of
                # running the full cascade. Reads Redis (C2 mirror) with a DB
                # fallback via the already-loaded session_row.
                _wl_from_cache = wishlist_cache.get(page.id, sender_psid)
                _wl_cart = _wl_from_cache if _wl_from_cache is not None else _get_cart(session_row)
                _wl_hit = _wishlist_fuzzy_match(_wl_cart, search_query)
                if _wl_hit is not None:
                    llm_cost_tracker.set_path("intent:product_search:wishlist_hit")
                    _wl_qty = _wl_hit.get("qty", 1)
                    reply = msg.get(
                        "cart.already_in_cart_short",
                        qty=_wl_qty,
                        hint=_hint_after_cart_update(_wl_hit["product_name"]),
                    )
                    print(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent=product_search:wishlist_hit product={_wl_hit['product_name']!r}", flush=True)
                    await send_text_message(sender_psid, reply, page_id, access_token)
                    return

                target_category = _detect_target_category(db, page.id, text)
                if target_category:
                    print(f"[CATEGORY ANCHOR] query={summarize_text(text)} -> filter category={target_category!r}", flush=True)

                # Price constraints — analyzer's structured output takes priority
                # (it handles multilingual phrasing "৳200-এর মধ্যে", "under 200 taka",
                # "200 tk er niche" reliably). extract_price_constraints stays as
                # the deterministic fallback for long messages where the analyzer
                # didn't run.
                if _analyzer_min is not None or _analyzer_max is not None:
                    min_price, max_price = _analyzer_min, _analyzer_max
                else:
                    price_constraints = extract_price_constraints(text)
                    min_price = price_constraints["min_price"]
                    max_price = price_constraints["max_price"]
                has_budget = min_price is not None or max_price is not None

                # Attribute filters (Phase 2) — descriptor-based narrowing.
                # Only set when the analyzer actually extracted something.
                _search_attrs = _analyzer_attrs if any(_analyzer_attrs.values()) else None
                has_attributes = bool(_search_attrs)

                if has_budget:
                    print(f"[PRICE FILTER] min={min_price} max={max_price} query={summarize_text(text)}", flush=True)
                if has_attributes:
                    print(f"[ATTR FILTER] {_search_attrs} query={summarize_text(text)}", flush=True)

                # Use pre-loaded search results if available (from Stage 1.5b),
                # otherwise search. Skip the shortcut whenever budget OR
                # attribute constraints are active — the pre-loaded results
                # weren't filtered against them.
                if ("search_results" in intent_result and intent_result["search_results"]
                        and not has_budget and not has_attributes):
                    result = {"results": intent_result["search_results"], "tier": "found"}
                else:
                    result = await search.search_products(
                        db, page.id, search_query,
                        category=target_category, limit=6,
                        min_price=min_price, max_price=max_price,
                        attributes=_search_attrs,
                        vertical_hint=_analyzer_vertical,
                    )

                tester_context.trace(
                    "search", query=search_query, tier=result.get("tier"), layer=result.get("match_layer"),
                    category=target_category, min_price=min_price, max_price=max_price, attributes=_search_attrs,
                    results=[
                        {"name": r.get("product_name"), "score": r.get("relevance_score"), "price": r.get("price"),
                         "discount_price": r.get("discount_price")}
                        for r in (result.get("results") or [])[:10]
                    ],
                )
                llm_cost_tracker.set_path(
                    f"intent:product_search:tier={result['tier']}"
                    + (f":cat={target_category}" if target_category else "")
                    + (f":budget_max={max_price}" if max_price else "")
                    + (f":budget_min={min_price}" if min_price else "")
                    + (f":attrs" if has_attributes else "")
                )

                # Build a budget label for messages (e.g. "under ৳400")
                def _budget_label():
                    if max_price and min_price:
                        return f"৳{format_currency(min_price)}–৳{format_currency(max_price)}"
                    if max_price:
                        return f"৳{format_currency(max_price)}-এর মধ্যে"
                    if min_price:
                        return f"৳{format_currency(min_price)}-এর উপরে"
                    return ""

                if result["tier"] == "choose":
                    _display, _used_top_selling = _sort_choose_results(db, page.id, result["results"], limit=5)
                    _has_more = len(result["results"]) > 5
                    names = "\n".join(
                        f"- {p['product_name']} ({_price_line(p)})" + (f"\n  🔗 {p['post_link']}" if p.get("post_link") else "")
                        for p in _display
                    )
                    _more_note = msg.get("product.more_available_note") if _has_more else ""
                    # A specific product (brand / size / variant) that no listed
                    # product matches — never existed, or on Hold and so hidden:
                    # say so instead of "yes, we have it". Budget and descriptor
                    # searches are not name lookups and keep their openings.
                    _asked = [] if (has_budget or has_attributes) else query_match.asked_terms(
                        search_query, text,
                        lambda ws: {w for n in product_service.product_names_containing_any(db, page.id, ws)
                                    for w in query_match.tokens(n)},
                    )
                    tester_context.trace(
                        "choose_header", asked_terms=_asked, shown=[p["product_name"] for p in _display],
                        covered=query_match.list_covers(_asked, [p["product_name"] for p in _display]) if _asked else None,
                    )
                    if _asked and not query_match.list_covers(_asked, [p["product_name"] for p in _display]):
                        _header = msg.get(
                            "header.unavailable_similar_offer" if any(p.get("discount_price") for p in _display)
                            else "header.unavailable_similar",
                            name=query_match.display_name(text, search_query),
                        )
                    elif _used_top_selling:
                        _header = msg.get("header.top_selling_five")
                    elif has_budget:
                        bl = _budget_label()
                        _header = msg.get("header.budget_available_cheap", label=bl)
                    else:
                        _header = msg.get("header.available_cheap")
                    reply = f"{_header}\n{names}{_more_note}" + _hint_choose(_display[0]["product_name"])
                    intent.set_last_search_results(db, sender_psid, page.id, _display)

                elif result["tier"] == "found":
                    p = result["results"][0]
                    if has_budget:
                        bl = _budget_label()
                        header = msg.get("header.budget_found", label=bl)
                    else:
                        header = msg.get("header.found_yes")
                    reply = _product_card(p, header)
                    intent.set_last_search_results(db, sender_psid, page.id, result["results"])

                elif result["tier"] == "similar":
                    p = result["results"][0]
                    header = msg.get("header.did_you_mean")
                    reply = _product_card(p, header)
                    intent.set_last_search_results(db, sender_psid, page.id, result["results"])

                else:  # tier == "none"
                    # Gap 4: budget-only query — customer asked for products within a
                    # price range without naming a specific product. Surface cheapest
                    # options from the full catalog instead of "not found".
                    _is_budget_only = has_budget and not search_query.strip()
                    if _is_budget_only:
                        _cheap = product_repo.find_cheapest_for_page(db, page.id, max_price=max_price, limit=5)
                        if _cheap:
                            bl = _budget_label()
                            _cheap_lines = "\n".join(
                                f"- {p.product_name} (৳{format_currency(p.discount_price if p.discount_price else p.price)})"
                                + (" 🎉" if p.discount_price else "")
                                + _product_link_line(p)
                                for p in _cheap
                            )
                            reply = msg.get("product.budget_dump", label=bl, lines=_cheap_lines) + _hint_choose(_cheap[0].product_name)
                            _cheap_dicts = [
                                {"id": str(p.id), "product_name": p.product_name,
                                 "price": float(p.price),
                                 "discount_price": float(p.discount_price) if p.discount_price else None,
                                 "post_link": p.post_link}
                                for p in _cheap
                            ]
                            intent.set_last_search_results(db, sender_psid, page.id, _cheap_dicts)
                            llm_cost_tracker.set_path(f"intent:product_search:tier=none:budget_catalog_dump")
                        else:
                            bl = _budget_label()
                            # Show the cheapest item we DO have so the customer has a reference
                            _any_cheap = product_repo.find_cheapest_for_page(db, page.id, limit=1)
                            if _any_cheap:
                                _p = _any_cheap[0]
                                _ep = _p.discount_price or _p.price
                                reply = msg.get(
                                    "product.budget_none_with_alt",
                                    label=bl, name=_p.product_name, price=format_currency(_ep),
                                )
                            else:
                                reply = msg.get("product.none_available")
                            llm_cost_tracker.set_path(f"intent:product_search:tier=none:budget_none")
                    else:
                        # Named-product miss — check if product exists outside budget first
                        budget_fallback_result = None
                        if has_budget:
                            budget_fallback_result = await search.search_products(
                                db, page.id, search_query, category=target_category, limit=5
                            )

                        if has_budget and budget_fallback_result and budget_fallback_result["tier"] != "none":
                            # Product exists but not within budget — show what IS available
                            bl = _budget_label()
                            out_names = "\n".join(
                                f"- {p['product_name']} ({_price_line(p)}){_product_link_line(p)}"
                                for p in budget_fallback_result["results"]
                            )
                            reply = msg.get("product.budget_exceeded", label=bl, lines=out_names)
                            intent.set_last_search_results(db, sender_psid, page.id, budget_fallback_result["results"])
                            llm_cost_tracker.set_path(f"intent:product_search:tier=none:budget_exceeded")
                        else:
                            # No products at all — try category upsell then catalog summary
                            category_items = []
                            if target_category:
                                category_items = product_service.list_products_by_category(
                                    db, page.id, target_category, limit=6
                                )

                            if category_items:
                                lines = "\n".join(
                                    f"- {p.product_name} (৳{format_currency(p.discount_price if p.discount_price else p.price)})"
                                    + (" 🎉" if p.discount_price else "")
                                    + _product_link_line(p)
                                    for p in category_items
                                )
                                reply = msg.get("product.category_upsell", category=target_category, lines=lines)
                                llm_cost_tracker.set_path(f"intent:product_search:tier=none:cat_upsell={target_category}")
                            else:
                                catalog_summary = _get_catalog_summary(db, page.id)
                                reply = msg.get("product.not_found_catalog", catalog_summary=catalog_summary)

            print(f"[REPLY] to={mask_psid(sender_psid)} query={summarize_text(text)} intent={intent_result['intent']} reply={summarize_text(reply)}", flush=True)
            await send_text_message(sender_psid, reply, page_id, access_token)
            return

        # CASE C — postback (unchanged)
        if event.get("postback"):
            payload = event["postback"].get("payload")
            await send_text_message(sender_psid, f"Postback received: {payload}", page_id, access_token)
    except Exception as _exc:
        print(f"[UNHANDLED ERROR] psid={mask_psid(sender_psid)} page={page_id} error={_exc}\n{traceback.format_exc()}", flush=True)
        if sender_psid and _err_access_token:
            try:
                await send_text_message(
                    sender_psid,
                    msg.get("error.generic"),
                    page_id, _err_access_token,
                )
            except Exception:
                pass
    finally:
        db.close()


def _wq_backorder_on(db, page_id) -> bool:
    _bp = business_profile_repo.get_by_page_id(db, page_id)
    return bool(_bp and _bp.backorder_enabled)


def _unorderable_cart_lines(db, page_id, cart: list[dict], backorder_on: bool) -> list[dict]:
    """N2 — cart lines whose product is gone, not live, on hold, or at
    stock 0 while backorder is off."""
    from app.modules.catalog.services import stock_service  # noqa: PLC0415
    bad = []
    for line in cart:
        raw_id = line.get("id")
        if not raw_id:
            continue
        try:
            prod = product_repo.get_by_id_for_page(db, uuid.UUID(str(raw_id)), page_id)
        except ValueError:
            prod = None
        if (
            prod is None
            or prod.review_status != "live"
            or not stock_service.is_orderable(prod, backorder_on)
        ):
            bad.append(line)
    return bad


def _reprice_cart_lines(db, page_id, cart: list[dict]) -> list[tuple[str, Decimal, Decimal]]:
    """S4 — bring each cart line's price/discount_price up to the product's
    current values (mutates `cart`). Returns (name, old_effective,
    new_effective) for every line whose effective price changed."""
    changes = []
    for line in cart:
        raw_id = line.get("id")
        if not raw_id:
            continue
        try:
            prod = product_repo.get_by_id_for_page(db, uuid.UUID(str(raw_id)), page_id)
        except ValueError:
            prod = None
        if prod is None:
            continue
        old_eff = Decimal(str(line.get("discount_price") or line.get("price") or 0))
        new_price = float(prod.price) if prod.price is not None else None
        new_disc = float(prod.discount_price) if prod.discount_price is not None else None
        new_eff = Decimal(str(new_disc or new_price or 0))
        line["price"] = new_price
        line["discount_price"] = new_disc
        if new_eff != old_eff:
            changes.append((line.get("product_name") or "?", old_eff, new_eff))
    return changes
