"""Page panel: the owner's orders — /api/page/orders/*.

Authed via `auth.get_current_page`. All data access is scoped to the authenticated Page.
"""
import asyncio
import uuid
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Query, status
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.modules.customers.services import orders
from app.core.database import get_db
from app.integrations.meta_graph import send_text_from_page
from app.constants import OrderStatus
from app.core.api_response import ApiResponse, ok, paginated
from app.core.list_query import ListParams, list_params
from app.modules.pages.repositories import page_operator_repo
from app.modules.pages.services import order_notice
from app.modules.ops.services import qa_access
from app.modules.bot.messages import msg as bot_msg
import logging

logger = logging.getLogger(__name__)


router = APIRouter(prefix="/api/page", tags=["page"])


# ==================== ORDERS ====================
def _group_address(group: models.OrderGroup) -> str:
    return orders.compose_address({
        "district": group.district,
        "upazila": group.upazila,
        "union_area": group.union_area,
        "post_code": group.post_code,
        "street_address": group.street_address,
        "landmark": group.landmark,
    })


def _serialize_section(order: models.Order, product_stocks: dict, codes: dict | None = None) -> dict:
    """Serialize one section (normal or preorder) under a group. For
    preorder sections we attach current per-line stock + a `can_convert`
    flag so the UI can gate the Convert button without a second call."""
    codes = codes or {}
    items = [
        {"product_name": oi.product_name, "price": oi.price, "quantity": oi.quantity,
         "product_id": str(oi.product_id) if oi.product_id else None,
         "code": codes.get(str(oi.product_id)) if oi.product_id else None}     # the code customers type, e.g. 101 → P101
        for oi in order.items
    ]
    row = {
        "id": order.id,
        "group_id": order.group_id,
        "section": order.section,
        "items": items,
        "total_price": order.total_price,
        "delivery_charge": order.delivery_charge,
        "status": order.status,
        "stock_held": order.stock_held,
        "admin_note": order.admin_note,
        "reviewed_at": order.reviewed_at,
        "created_at": order.created_at,
        "updated_at": order.updated_at,
    }
    if order.section == "preorder" and order.items:
        can_convert = True
        for line in order.items:
            stock = product_stocks.get(line.product_id, 0)
            qty = int(line.quantity or 0)
            can_convert = can_convert and bool(line.product_id and stock >= qty)
        row["can_convert"] = can_convert
    return row


def _serialize_group(group: models.OrderGroup, product_stocks: dict,
                     window_seconds: Optional[int], codes: dict | None = None) -> dict:
    """Serialize an OrderGroup with its sections nested underneath. codes: {product id: product code}."""
    return {
        "id": group.id,
        "order_code": group.order_code,
        "page_id": group.page_id,
        "psid": group.psid,
        "customer_name": group.customer_name,
        "customer_phone": group.customer_phone,
        "district": group.district,
        "upazila": group.upazila,
        "union_area": group.union_area,
        "post_code": group.post_code,
        "street_address": group.street_address,
        "landmark": group.landmark,
        "subtotal": group.subtotal,
        "delivery_zone": group.delivery_zone,
        "delivery_charge": group.delivery_charge,
        "total_price": group.total_price,
        "transaction_id": group.transaction_id,
        "payment_phone": group.payment_phone,
        "payment_method": group.payment_method,
        "from_sheet_at": group.from_sheet_at,
        "normal_confirmed_at": group.normal_confirmed_at,
        "created_at": group.created_at,
        "updated_at": group.updated_at,
        "messaging_window_remaining_seconds": window_seconds,
        "sections": [_serialize_section(s, product_stocks, codes) for s in group.sections],
    }


@router.get("/orders", response_model=ApiResponse)
def list_orders(
    params: ListParams = Depends(list_params),
    status_filter: Optional[str] = Query(None, alias="status"),
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    """One page of OrderGroups: ?offset&limit&q&sort&order&status. With `status`, only groups with at
    least one section in that status; sections of other statuses on the same group still appear underneath.
    `counts` holds the number of groups per status over all of the page's orders (for the tabs).
    """
    from app.modules.bot.services import intent as bot_intent
    groups, total = page_operator_repo.list_groups_page(db, page.id, params, section_status=status_filter)
    # Bulk-load stock for every preorder line in the payload so we can
    # decide `can_convert` per section without N+1 queries.
    pids = {
        oi.product_id
        for g in groups for sec in g.sections for oi in sec.items
        if sec.section == "preorder" and oi.product_id
    }
    from app.modules.catalog.services import product_service
    stock_by_pid = product_service.stock_by_ids(db, pids)

    from app.modules.catalog.services import variant_service
    codes = variant_service.codes_for_products(
        db, page.id, {oi.product_id for g in groups for sec in g.sections for oi in sec.items if oi.product_id})

    payload = []
    for g in groups:
        # Meta 24h window is per-conversation; compute once per group.
        needs_window = any(
            sec.status in (
                OrderStatus.AWAITING_ADMIN_REVIEW,
                OrderStatus.AWAITING_PAYMENT_CORRECTION,
            )
            for sec in g.sections
        )
        window_seconds = (
            bot_intent.meta_window_remaining_seconds(db, g.psid, g.page_id)
            if needs_window else None
        )
        payload.append(_serialize_group(g, stock_by_pid, window_seconds, codes))

    response = paginated(payload, total, params.offset, params.limit, "Orders retrieved.")
    response.data["counts"] = page_operator_repo.group_counts_by_status(db, page.id)
    return response


# ==================== PAGE-OWNER APPROVAL ====================
async def _notify_customer(db, page: models.Page, group: models.OrderGroup, message: str,
                           form: str | None = None) -> bool:
    """Send `message` to the group's PSID iff we're inside the Meta 24-h
    window, then `form` (when given) as its own second message so it can be copied whole.
    Returns True if sent, False if blocked or send failed."""
    from app.modules.bot.services import intent as bot_intent
    if group.created_at and datetime.utcnow() - group.created_at > timedelta(hours=24):
        return False                         # older than 24 h (also fetched back from the sheet): the owner phones
    remaining = bot_intent.meta_window_remaining_seconds(db, group.psid, group.page_id)
    if remaining is None or remaining <= 0:
        return False
    try:
        # Sync Meta Graph API call offloaded to a thread so it never blocks
        # the event loop other concurrent requests share (up to 15s timeout).
        await asyncio.to_thread(
            send_text_from_page,
            page.meta_page_id, page.meta_page_access_token,
            group.psid, message,
        )
        if form:
            await asyncio.to_thread(
                send_text_from_page,
                page.meta_page_id, page.meta_page_access_token,
                group.psid, form,
            )
        return True
    except Exception as exc:
        logger.warning(f"[notify] send failed group={group.id} err={exc}")
        return False


@router.post("/orders/{order_id}/approve", response_model=ApiResponse)
async def approve_section(
    request: Request,
    order_id: uuid.UUID,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    """Approve one section under an OrderGroup. It stays as `confirmed` until the daily order export
    moves it to the owner's Google Sheet. A preorder, or an order fetched back from the sheet, takes its
    stock now (409 when there is not enough)."""
    from app.modules.customers.services import order_review
    qa_access.guard_test_target(request, db, page_id=page.id, order_id=order_id)
    try:
        order = order_review.approve_for_page(db, order_id, page.id)
    except order_review.NotEnoughStock as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found or it cannot be approved now.",
        )
    group = order.group
    notify_text = order_notice.approved_notice(db, page, group)
    notified = await _notify_customer(db, page, group, notify_text)
    return ok(
        {"id": str(order_id), "group_id": str(group.id), "notified": notified},
        "Order approved.",
    )


@router.post("/orders/{order_id}/mark-payment-correction", response_model=ApiResponse)
async def mark_payment_correction(
    request: Request,
    order_id: uuid.UUID,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    """Group-level action: clears payment on the OrderGroup, flips every
    section to awaiting_payment_correction, and re-sends the payment
    form. Refuses (409) if the Meta 24h window is closed."""
    from app.modules.customers.services import order_review
    from app.modules.bot.services.messenger.replies import _payment_form_lines
    qa_access.guard_test_target(request, db, page_id=page.id, order_id=order_id)
    try:
        order = order_review.mark_payment_correction_needed(db, order_id, page.id)
    except order_review.MetaWindowClosed:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "meta_window_closed",
                "message": (
                    "কাস্টমারের সাথে ২৪ ঘণ্টার Messenger উইন্ডো বন্ধ। "
                    "কাস্টমার আবার মেসেজ পাঠালে বাটনটি সক্রিয় হবে।"
                ),
            },
        )
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found or not in a correctable state.",
        )
    group = order.group
    header = bot_msg.get("payment.correction_needed")
    _form_header, _form_body = _payment_form_lines(db, page.id, group.psid)
    outbound = f"{header}\n\n{_form_header}"
    notified = await _notify_customer(db, page, group, outbound, form=_form_body)
    return ok(
        {"id": str(order_id), "group_id": str(group.id), "notified": notified},
        "Payment correction requested — customer notified.",
    )


@router.post("/orders/{order_id}/cancel", response_model=ApiResponse)
async def cancel_section(
    request: Request,
    order_id: uuid.UUID,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    """Cancel one section that is not approved yet. Its reserved stock goes back; it stays (as cancelled)
    until the daily export moves it to the owner's sheet. The customer is told when Meta still allows it."""
    from app.modules.customers.services import order_review
    qa_access.guard_test_target(request, db, page_id=page.id, order_id=order_id)
    order = order_review.cancel_for_page(db, order_id, page.id)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="Order not found or it cannot be cancelled now.")
    group = order.group
    notified = await _notify_customer(db, page, group, order_notice.cancelled_notice(db, page, group))
    return ok({"id": str(order_id), "group_id": str(group.id), "notified": notified}, "Order cancelled.")
