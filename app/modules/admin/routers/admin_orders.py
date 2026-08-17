"""S8.M11 / S8.M12 — admin order-review router.

Endpoints:
  GET  /api/admin/orders/pending?page_id=&offset=&limit=
  POST /api/admin/orders/{order_id}/approve         → confirms + notifies customer
  POST /api/admin/orders/{order_id}/reject          → rejects + notifies customer with admin note

Notify path uses the S4.M4 24-h window check. If the window is closed the send
is skipped and the response surfaces `notified=false` so the admin UI can show
a "customer will not receive the automated message" warning.
"""
from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.database import get_db
from app.core.api_response import ok
from app.integrations.meta_graph import send_text_from_page
from app.modules.customers.services import order_review
from app.modules.pages.services import page_service
from app.modules.bot.services import intent as bot_intent

router = APIRouter(prefix="/api/admin/orders", tags=["admin-orders"])

_ADMIN = auth.get_current_admin


def _serialize(order: models.Order) -> dict:
    return {
        "id": str(order.id),
        "page_id": str(order.page_id),
        "psid": order.psid,
        "customer_name": order.customer_name,
        "customer_phone": order.customer_phone,
        "customer_address": order.customer_address,
        "delivery_zone": order.delivery_zone,
        "delivery_charge": float(order.delivery_charge) if order.delivery_charge is not None else None,
        "total_price": float(order.total_price) if order.total_price is not None else None,
        "transaction_id": order.transaction_id,
        "payer_phone": order.payer_phone,
        "status": order.status,
        "admin_note": order.admin_note,
        "reviewed_at": order.reviewed_at.isoformat() + "Z" if order.reviewed_at else None,
        "created_at": order.created_at.isoformat() + "Z" if order.created_at else None,
    }


def _window_remaining_seconds(db: Session, page_id: uuid.UUID, psid: str) -> int | None:
    return bot_intent.meta_window_remaining_seconds(db, psid, page_id)


@router.get("/pending")
def list_pending(
    page_id: Optional[uuid.UUID] = Query(None),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    result = order_review.list_awaiting_review(db, page_id, offset, limit)
    items = []
    for o in result["items"]:
        row = _serialize(o)
        row["messaging_window_remaining_seconds"] = _window_remaining_seconds(db, o.page_id, o.psid)
        items.append(row)
    return ok({
        "items": items,
        "total": result["total"],
        "offset": result["offset"],
        "limit": result["limit"],
    }, f"{result['total']} order(s) awaiting review.")


async def _notify_customer(db: Session, order: models.Order, message: str) -> bool:
    """Send `message` to the customer's PSID iff we're still inside the Meta
    24-h window. Returns True if sent, False if the window has closed."""
    remaining = _window_remaining_seconds(db, order.page_id, order.psid)
    if remaining is None or remaining <= 0:
        return False
    page = page_service.get_page(db, order.page_id)
    if not page:
        return False
    try:
        send_text_from_page(
            page.meta_page_id, page.meta_page_access_token,
            order.psid, message,
        )
        return True
    except Exception as exc:
        # Notify failure shouldn't roll back the approve/reject decision.
        print(f"[S8.M12] send failed order={order.id} err={exc}", flush=True)
        return False


@router.post("/{order_id}/approve")
async def approve_order(
    order_id: uuid.UUID,
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    order = order_review.approve(db, order_id, admin.id)
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found or not in awaiting_admin_review state.",
        )
    # S8.M12 — approve reply. Delivery ETA falls back to a generic Bangla note
    # if the page hasn't set max_delivery_days; address is echoed from Order.
    bp = page_service.get_business_profile(db, order.page_id)
    max_days = bp.max_delivery_days if bp else None
    days_str = str(max_days) if max_days else "কয়েক"
    msg = (
        "আপনার পেমেন্ট নিশ্চিত হয়েছে! ✅\n"
        f"আনুমানিক {days_str} দিনের মধ্যে ডেলিভারি হবে।\n"
        f"ডেলিভারি ঠিকানা: {order.customer_address or '—'}\n"
        "ধন্যবাদ আমাদের সাথে থাকার জন্য! 😊"
    )
    notified = await _notify_customer(db, order, msg)
    return ok({**_serialize(order), "notified": notified}, "Order approved.")


@router.post("/{order_id}/reject")
async def reject_order(
    order_id: uuid.UUID,
    payload: dict,
    admin: models.Admin = Depends(_ADMIN),
    db: Session = Depends(get_db),
):
    note = (payload.get("admin_note") or "").strip()
    if len(note) < 5:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="admin_note is required (min 5 chars).",
        )
    order = order_review.reject(db, order_id, admin.id, note)
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found or not in awaiting_admin_review state.",
        )
    msg = (
        "দুঃখিত, আপনার অর্ডারটি এই মুহূর্তে গ্রহণ করা যাচ্ছে না। 😔\n"
        f"কারণ: {note}\n"
        "প্রয়োজন হলে আমাদের পেজে সরাসরি মেসেজ করুন।"
    )
    notified = await _notify_customer(db, order, msg)
    return ok({**_serialize(order), "notified": notified}, "Order rejected.")
