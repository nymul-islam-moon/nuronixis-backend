"""Page routes — /page/*

Per-page operator endpoints. Authed via `auth.get_current_page` (PageBearer JWT
scheme). All data access is scoped to the authenticated Page — Products, Orders
and ConversationSessions all belong to a single Page, so a merchant with two
pages sees two independent catalogs and customer bases.
"""
import uuid
import time
import random
from datetime import datetime, timedelta
from typing import Optional
from app.shared.system_log import system_log  # SYSTEM_LOG

from fastapi import APIRouter, Depends, HTTPException, Request, Query, status
from sqlalchemy import func, case
from sqlalchemy.orm import Session

from app import models, schemas
from app.core import auth, cache, rate_limiting
from app.modules.catalog.services.search import cascade as search
from app.modules.customers.services import inventory, orders
from app.core.database import get_db
from app.modules.bot.services.messenger import send_text_message
from app.modules.bot.services import recent_messages
from app.integrations.meta_graph import send_text_from_page
from app.constants import OrderStatus, ConversationPhase
from app.core.api_response import ApiResponse, ok, paginated
from app.modules.pages.repositories import page_operator_repo
from app.modules.pages.services import address_fields as _addr_fields
from app.modules.bot.messages import msg as bot_msg


router = APIRouter(prefix="/api/page", tags=["page"])


ORDER_SPAM_REPLY = (
    "দুঃখিত, আপনার প্রদত্ত তথ্য যাচাই করা যায়নি। 😔 "
    "দয়া করে সঠিক তথ্য দিয়ে আবার অর্ডার ফর্মটি পূরণ করুন।"
)
def _get_or_create_business_profile(db: Session, page: models.Page) -> models.BusinessProfile:
    bp = page_operator_repo.get_business_profile(db, page.id)
    if not bp:
        from app.modules.pages.services.address_fields import DEFAULT_ADDRESS_FIELD_CONFIG
        bp = models.BusinessProfile(
            page_id=page.id,
            address_field_config=list(DEFAULT_ADDRESS_FIELD_CONFIG),
        )
        db.add(bp)
        db.commit()
        db.refresh(bp)
    return bp


def _business_info_payload(bp: models.BusinessProfile) -> dict:
    return {
        "business_address": bp.business_address,
        "contact_phone": bp.contact_phone,
        "delivery_charge_default": float(bp.delivery_charge_default) if bp.delivery_charge_default is not None else None,
        "delivery_area_overrides": bp.delivery_area_overrides or [],
        "max_delivery_days": bp.max_delivery_days,
        "return_policy": bp.return_policy,
        "cod_enabled": bp.cod_enabled,
        "accepted_payment_methods": bp.accepted_payment_methods or [],
        "business_types": bp.business_types or [],
        "address_field_config": _addr_fields.normalize_config(bp.address_field_config),
    }


# ==================== AUTH ====================
@router.get("/me")
def page_me(page: models.Page = Depends(auth.get_current_page)):
    return ok(
        {
            "id": page.id,
            "page_name": page.page_name,
            "page_username": page.page_username,
            "meta_page_id": page.meta_page_id,
            "is_meta_connected": page.is_meta_connected,
            "llm_enabled": page.llm_enabled,
            "created_at": page.created_at,
        },
        "Page profile retrieved.",
    )


# ==================== MY ACCOUNT ====================
@router.get("/me/account", response_model=ApiResponse)
def my_account(page: models.Page = Depends(auth.get_current_page),
               db: Session = Depends(get_db)):
    """Page-owner account information."""
    payload = {
        "page_id": str(page.id),
        "page_name": page.page_name,
        "page_username": page.page_username,
        "page_description": page.page_description,
        "llm_enabled": page.llm_enabled,
        "is_meta_connected": page.is_meta_connected,
    }
    return ok(payload, "Account overview retrieved.")


@router.get("/me/costs", response_model=ApiResponse)
def my_costs(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=500),
             page: models.Page = Depends(auth.get_current_page),
             db: Session = Depends(get_db)):
    """Page-owner sees their own cost logs."""
    from app.modules.billing.services import cost_log_service
    from app.schemas_admin import CostLogOut
    items = cost_log_service.list_for_page(db, page.id, offset, limit)
    total = cost_log_service.count_for_page(db, page.id)
    out = [CostLogOut.model_validate(c).model_dump() for c in items]
    return paginated(out, total, offset, limit, "Cost logs retrieved.")


# ==================== BUSINESS INFO ====================
# Single endpoint answers every business question an end customer might ask
# (location, delivery, return policy, payment, business types).
@router.get("/business-info", response_model=ApiResponse)
def get_business_info(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    bp = _get_or_create_business_profile(db, page)
    return ok(_business_info_payload(bp), "Business info retrieved.")


@router.put(
    "/business-info",
    response_model=ApiResponse,
    summary="Update business profile",
    description="""
Update the page's business profile. Send **only the fields you want to change** — omitted fields are left untouched.

---

### Field reference

| Field | Type | Description |
|---|---|---|
| `business_address` | string | Physical address shown to customers |
| `delivery_charge_default` | float | Default delivery fee (BDT) applied when no area override matches |
| `delivery_area_overrides` | list | Per-area delivery charges — see format below |
| `max_delivery_days` | int | Maximum delivery time in days |
| `return_policy` | string | Free-text return/refund policy shown to customers |
| `cod_enabled` | bool | Whether Cash on Delivery is accepted |
| `accepted_payment_methods` | list | Mobile banking / card methods — see format below |

---

### `delivery_area_overrides` format
```json
[
  {"area": "Dhaka", "charge": 60},
  {"area": "Chittagong", "charge": 100},
  {"area": "Outside Dhaka", "charge": 150}
]
```

### `accepted_payment_methods` format
```json
[
  {"method": "bkash", "number": "01XXXXXXXXX"},
  {"method": "nagad", "number": "01XXXXXXXXX"},
  {"method": "rocket", "number": "01XXXXXXXXX"}
]
```

---

### Minimal example (enable LLM — required fields)
```json
{
  "business_address": "Dhaka, Bangladesh",
  "cod_enabled": true
}
```

### Full example
```json
{
  "business_address": "Mirpur-10, Dhaka, Bangladesh",
  "delivery_charge_default": 120,
  "delivery_area_overrides": [
    {"area": "Dhaka", "charge": 60},
    {"area": "Outside Dhaka", "charge": 150}
  ],
  "max_delivery_days": 4,
  "return_policy": "Defective items can be returned within 3 days of delivery.",
  "cod_enabled": true,
  "accepted_payment_methods": [
    {"method": "bkash", "number": "01339315497"},
    {"method": "nagad", "number": "01339315497"}
  ]
}
```
""",
)
def update_business_info(
    data: schemas.BusinessInfoUpdate,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    bp = _get_or_create_business_profile(db, page)
    payload = data.model_dump(exclude_unset=True)
    updated_fields = list(payload.keys())
    if "address_field_config" in payload:
        try:
            payload["address_field_config"] = _addr_fields.validate_config(
                payload["address_field_config"]
            )
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    for field, value in payload.items():
        if hasattr(bp, field):
            setattr(bp, field, value)
    db.commit()
    db.refresh(bp)
    system_log("business_info_updated", page_id=str(page.id), fields=updated_fields)  # SYSTEM_LOG
    return ok(_business_info_payload(bp), "Business info updated.")


# ==================== MESSAGES (in-memory) ====================
@router.get("/messages")
def list_messages(page: models.Page = Depends(auth.get_current_page)):
    mine = recent_messages.list_for_meta_page(page.meta_page_id)
    return ok({"count": len(mine), "messages": list(reversed(mine))}, "Messages retrieved.")


@router.post("/messages")
def send_message(
    data: schemas.SendMessage,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    # S8.C1 — opt-in / opt-out check removed (was S4.M6). Send gate now
    # only enforces the S4.M4 24-h window + S4.M7 message-tag rules.
    # S4.M4 — Meta 24-hour messaging window. Freeform text is only allowed
    # inside 24 h. Outside 24 h, S4.M7 allows the send only if the caller
    # supplies a valid Meta message tag (CONFIRMED_EVENT_UPDATE /
    # POST_PURCHASE_UPDATE / ACCOUNT_UPDATE).
    from app.modules.bot.services import intent as bot_intent
    from app.integrations.meta_graph import VALID_MESSAGE_TAGS
    within_window = bot_intent.is_within_24h_window(db, data.recipient_psid, page.id)
    if not within_window and not data.message_tag:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Outside Meta's 24-hour messaging window for this customer. "
                "Supply a valid message_tag (one of "
                f"{sorted(VALID_MESSAGE_TAGS)}) to send anyway."
            ),
        )
    if data.message_tag and data.message_tag not in VALID_MESSAGE_TAGS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid message_tag '{data.message_tag}'. Must be one of {sorted(VALID_MESSAGE_TAGS)}.",
        )
    # Inside 24 h and no tag → RESPONSE (default).
    # Inside 24 h and tag supplied → still use RESPONSE (tag ignored to
    # save Meta from double-billing the tag against the merchant's quota).
    tag_to_use = data.message_tag if not within_window else None
    result = send_text_from_page(page.meta_page_id, page.meta_page_access_token,
                                 data.recipient_psid, data.text, message_tag=tag_to_use)
    return ok({
        "sent_to": data.recipient_psid,
        "text": data.text,
        "message_tag": tag_to_use,
        "meta_response": result,
    }, "Message sent.")


# ==================== ORDERS (S8.C6 — self-describing) ====================
def _order_address(order: models.Order) -> str:
    """Compose the structured BD address columns into a display string."""
    return orders.compose_address({
        "district": order.district,
        "upazila": order.upazila,
        "union_area": order.union_area,
        "post_code": order.post_code,
        "street_address": order.street_address,
        "landmark": order.landmark,
    })


def _serialize_order(order: models.Order) -> dict:
    items = [
        {"product_name": oi.product_name, "price": oi.price, "quantity": oi.quantity}
        for oi in order.items
    ]
    return {
        "id": order.id,
        "order_code": order.order_code,
        "page_id": order.page_id,
        "psid": order.psid,
        "customer_name": order.customer_name,
        "customer_phone": order.customer_phone,
        "district": order.district,
        "upazila": order.upazila,
        "union_area": order.union_area,
        "post_code": order.post_code,
        "street_address": order.street_address,
        "landmark": order.landmark,
        "items": items,
        "total_price": order.total_price,
        "delivery_zone": order.delivery_zone,
        "delivery_charge": order.delivery_charge,
        "transaction_id": order.transaction_id,
        "payer_phone": order.payer_phone,
        "payment_method": order.payment_method,
        "status": order.status,
        "created_at": order.created_at,
        "updated_at": order.updated_at,
    }


def _get_owned_order(db: Session, order_id: uuid.UUID, page_id):
    return page_operator_repo.find_owned_order(db, order_id, page_id)


@router.get("/orders", response_model=ApiResponse)
def list_orders(
    status_filter: Optional[str] = Query(None, alias="status"),
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    orders = page_operator_repo.list_orders_for_page(db, page.id, status=status_filter)
    # For preorders the UI needs current product stock + can_convert on each
    # row so the Convert button can be gated without a second call. Preorder
    # Orders carry exactly one line item by construction.
    stock_by_pid: dict = {}
    if status_filter == OrderStatus.PREORDER:
        pids = {oi.product_id for o in orders for oi in o.items if oi.product_id}
        if pids:
            rows = (
                db.query(models.Product.id, models.Product.stock)
                .filter(models.Product.id.in_(pids))
                .all()
            )
            stock_by_pid = {pid: int(stock or 0) for pid, stock in rows}
    payload_orders = []
    for o in orders:
        row = _serialize_order(o)
        if status_filter == OrderStatus.PREORDER and o.items:
            line = o.items[0]
            stock = stock_by_pid.get(line.product_id, 0)
            qty = int(line.quantity or 0)
            row["product_stock"] = stock
            row["can_convert"] = bool(line.product_id and stock >= qty)
        payload_orders.append(row)
    return ok({"count": len(payload_orders), "orders": payload_orders}, "Orders retrieved.")


# ==================== S8.M11 PENDING-ORDER APPROVAL (page-owner) ====================
@router.get("/orders/pending", response_model=ApiResponse)
def list_pending_orders(
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    """Orders on THIS page awaiting the page-owner's review, each enriched
    with the Meta 24-h messaging-window countdown so the UI can flag rows
    where the customer notification will be blocked."""
    from app.modules.customers.services import order_review
    from app.modules.bot.services import intent as bot_intent
    result = order_review.list_awaiting_review_for_page(db, page.id, offset, limit)
    items = []
    for o in result["items"]:
        row = _serialize_order(o)
        row["payer_phone"] = o.payer_phone
        row["messaging_window_remaining_seconds"] = bot_intent.meta_window_remaining_seconds(
            db, o.psid, o.page_id,
        )
        items.append(row)
    return ok({
        "items": items,
        "total": result["total"],
        "offset": result["offset"],
        "limit": result["limit"],
    }, f"{result['total']} order(s) awaiting your review.")


async def _notify_customer_of_review(db, page: models.Page, order: models.Order, message: str) -> bool:
    """Send `message` to the order's PSID iff we're still inside the Meta
    24-h window. Returns True if sent, False if blocked or send failed."""
    from app.modules.bot.services import intent as bot_intent
    remaining = bot_intent.meta_window_remaining_seconds(db, order.psid, order.page_id)
    if remaining is None or remaining <= 0:
        return False
    try:
        send_text_from_page(
            page.meta_page_id, page.meta_page_access_token,
            order.psid, message,
        )
        return True
    except Exception as exc:
        print(f"[S8.M12] send failed order={order.id} err={exc}", flush=True)
        return False


@router.post("/orders/{order_id}/approve", response_model=ApiResponse)
async def approve_pending_order(
    order_id: uuid.UUID,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    from app.modules.customers.services import order_review
    order = order_review.approve_for_page(db, order_id, page.id)
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found or not in awaiting_admin_review state.",
        )
    bp = page_operator_repo.get_business_profile(db, page.id)
    max_days = bp.max_delivery_days if bp else None
    days_str = str(max_days) if max_days else "কয়েক"
    contact_line = (
        bot_msg.get("order.approved_contact_line", contact_phone=bp.contact_phone)
        if bp and bp.contact_phone else ""
    )
    notify_text = bot_msg.get(
        "order.approved_confirmation",
        days=days_str,
        address=_order_address(order) or "—",
        contact_line=contact_line,
        page_name=page.page_name or "আমাদের পেজ",
    )
    notified = await _notify_customer_of_review(db, page, order, notify_text)
    snapshot = _serialize_order(order)
    db.delete(order)
    db.commit()
    return ok({**snapshot, "notified": notified, "deleted": True}, "Order approved.")


@router.post("/orders/{order_id}/reject", response_model=ApiResponse)
async def reject_pending_order(
    order_id: uuid.UUID,
    payload: dict,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    from app.modules.customers.services import order_review
    note = (payload.get("admin_note") or "").strip()
    if len(note) < 5:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="admin_note is required (min 5 chars).",
        )
    order = order_review.reject_for_page(db, order_id, page.id, note)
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
    notified = await _notify_customer_of_review(db, page, order, msg)
    snapshot = _serialize_order(order)
    db.delete(order)
    db.commit()
    return ok({**snapshot, "notified": notified, "deleted": True}, "Order rejected.")


@router.post("/orders/{order_id}/spam", response_model=ApiResponse)
async def spam_order(
    order_id: uuid.UUID,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    order = _get_owned_order(db, order_id, page.id)
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")

    if order.status != OrderStatus.PENDING:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Only pending orders can be rejected, current status: {order.status}",
        )

    # Release any stock reserved at order-place. Preorder Orders never held
    # stock so their delete needs no release (they can't hit this endpoint
    # anyway — status guard above).
    for item in order.items:
        if item.product_id is not None:
            inventory.release_reserved(db, item.product_id, item.quantity)

    session_row = page_operator_repo.find_session(db, order.psid, page.id)
    if session_row:
        session_row.phase = ConversationPhase.DISCOVERY
        session_row.awaiting_cancel_confirmation = False

    snapshot = _serialize_order(order)
    psid = order.psid
    db.delete(order)
    db.commit()

    await send_text_message(psid, ORDER_SPAM_REPLY, page.meta_page_id, page.meta_page_access_token)

    return ok({**snapshot, "deleted": True}, "Order marked as spam.")


@router.delete("/orders/{order_id}")
def delete_order(
    order_id: uuid.UUID,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    order = _get_owned_order(db, order_id, page.id)
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    db.delete(order)
    db.commit()
    return ok({"deleted_order_id": order_id}, "Order deleted.")


# ==================== PREORDERS (page-owner FIFO queue + manual convert) ====================
@router.get("/preorders", response_model=ApiResponse)
def list_preorders(
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    """FIFO list of every preorder OrderItem for this page. Each row carries
    the product's current stock so the UI can enable/disable the Convert
    button without a second call."""
    rows = (
        db.query(models.OrderItem, models.Order, models.Product)
        .join(models.Order, models.Order.id == models.OrderItem.order_id)
        .join(models.Product, models.Product.id == models.OrderItem.product_id, isouter=True)
        .filter(
            models.Order.page_id == page.id,
            models.Order.status == "preorder",
        )
        .order_by(models.Order.created_at.asc(), models.OrderItem.id.asc())
        .all()
    )
    items = []
    for oi, order, product in rows:
        qty = int(oi.quantity or 0)
        stock = int(product.stock or 0) if product else 0
        items.append({
            "item_id": str(oi.id),
            "order_id": str(order.id),
            "order_code": order.order_code,
            "product_id": str(oi.product_id) if oi.product_id else None,
            "product_name": oi.product_name,
            "quantity": qty,
            "unit_price": float(oi.price) if oi.price is not None else None,
            "product_stock": stock,
            "can_convert": bool(oi.product_id and stock >= qty),
            "customer_name": order.customer_name,
            "customer_phone": order.customer_phone,
            "created_at": order.created_at,
        })
    return ok({"items": items, "count": len(items)}, f"{len(items)} preorder line(s).")


@router.post("/preorders/{item_id}/convert", response_model=ApiResponse)
def convert_preorder(
    item_id: uuid.UUID,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    """Manually promote one preorder line to normal. Owner-only override of
    strict-FIFO. Refuses when product stock is less than the line's quantity."""
    row = (
        db.query(models.OrderItem, models.Order)
        .join(models.Order, models.Order.id == models.OrderItem.order_id)
        .filter(
            models.OrderItem.id == item_id,
            models.Order.page_id == page.id,
        )
        .first()
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preorder line not found.")
    oi, order = row
    if order.status != "preorder":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Line is not a preorder.")
    if oi.product_id is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Line has no product reference.")
    locked = page_operator_repo.lock_product_for_update(db, oi.product_id)
    if locked is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found.")
    need = int(oi.quantity or 0)
    available = int(locked.stock or 0)
    if available < need:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Stock ({available}) is less than preorder quantity ({need}). Refill first.",
        )
    locked.stock = available - need
    order.status = "awaiting_admin_review"
    db.add(locked)
    db.add(order)
    db.commit()
    return ok(
        {
            "item_id": str(oi.id),
            "product_id": str(oi.product_id),
            "quantity": need,
            "product_stock_after": int(locked.stock),
        },
        "Preorder converted.",
    )


# S8.C6 — /customer-profiles and /cart endpoints removed. Orders are the only
# customer-facing surface now; the S8.M9-M12 direct-order flow will replace
# the multi-item cart with a single-form checkout.


# ==================== PRODUCTS ====================
def _build_products_summary(db: Session, page_id) -> dict:
    """Thin wrapper around page_operator_repo.products_summary — kept as a
    router helper so `include_summary=true` composition stays inline."""
    summary = page_operator_repo.products_summary(db, page_id)
    if summary.get("last_upload_at") is not None:
        summary["last_upload_at"] = summary["last_upload_at"].isoformat() + "Z"
    return summary


@router.get("/products")
def list_products(
    skip: int = 0,
    limit: int = 50,
    include_summary: bool = False,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    """Paginated product list for the calling page.

    Default response is a bare list of products. Pass `include_summary=true`
    to wrap the response as `{summary: {...}, items: [...]}` — useful on the
    first load of a products page so the frontend gets totals + filters in a
    single call. Omit it on subsequent paginated scrolls to avoid recomputing
    the summary."""
    from app.modules.catalog.repositories import product_repo
    items = page_operator_repo.list_products_for_page(db, page.id, offset=skip, limit=limit)
    pending_map = product_repo.pending_quantity_map(db, page.id)
    items_out = []
    for p in items:
        row = schemas.ProductResponse.model_validate(p).model_dump(mode="json")
        row["pending_order_qty"] = int(pending_map.get(p.id, 0))
        if row["pending_order_qty"] > 0:
            nxt = product_repo.next_preorder_line(db, p.id)
            row["next_refill_qty"] = int(nxt.quantity) if nxt else None
        items_out.append(row)
    if include_summary:
        return ok({"summary": _build_products_summary(db, page.id), "items": items_out}, "Products retrieved.")
    return paginated(items_out, len(items_out), skip, limit, "Products retrieved.")


@router.patch("/products/{product_id}/price-stock", response_model=ApiResponse)
def update_product_price_stock(
    product_id: uuid.UUID,
    update: schemas.PriceStockUpdate,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    if (
        update.price is None
        and update.discount_price is None
        and update.stock is None
        and update.post_link is None
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one of 'price', 'discount_price', 'stock', or 'post_link' must be provided",
        )

    max_retries = 3
    for attempt in range(max_retries):
        try:
            product = page_operator_repo.find_product_for_page(db, product_id, page.id)
            if not product:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Product not found",
                )

            current_version = product.version
            new_price = update.price if update.price is not None else product.price
            new_discount_price = update.discount_price if update.discount_price is not None else product.discount_price
            new_stock = update.stock if update.stock is not None else product.stock
            new_post_link = update.post_link if update.post_link is not None else product.post_link

            rows_updated = page_operator_repo.update_price_stock_optimistic(
                db,
                product_id=product_id,
                current_version=current_version,
                new_price=new_price,
                new_discount_price=new_discount_price,
                new_stock=new_stock,
                new_post_link=new_post_link,
            )
            db.commit()

            if rows_updated == 1:
                from app.modules.catalog.repositories import product_repo
                updated_product = page_operator_repo.get_product_by_id(db, product_id)
                promoted = 0
                if update.stock is not None:
                    promoted = inventory.promote_preorders(db, product_id)
                    if promoted:
                        updated_product = page_operator_repo.get_product_by_id(db, product_id)
                payload = schemas.ProductResponse.model_validate(updated_product).model_dump(mode="json")
                payload["pending_order_qty"] = int(product_repo.pending_quantity_map(db, page.id).get(product_id, 0))
                if payload["pending_order_qty"] > 0:
                    nxt = product_repo.next_preorder_line(db, product_id)
                    payload["next_refill_qty"] = int(nxt.quantity) if nxt else None
                payload["promoted_preorders"] = promoted
                return ok(payload, "Product updated.")

            db.rollback()
            if attempt < max_retries - 1:
                time.sleep((10 + random.randint(0, 40)) / 1000.0)

        except HTTPException:
            raise
        except Exception as e:
            db.rollback()
            print(f"[PRICE_STOCK_UPDATE] Error: {e}", flush=True)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to update product: {str(e)}",
            )

    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Product is under high contention. Please retry your update.",
    )


@router.delete("/products/{product_id}")
def delete_product(
    product_id: uuid.UUID,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    product = page_operator_repo.find_product_for_page(db, product_id, page.id)
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    from app.modules.billing.services import page_account_service as _acc_svc
    _acc_svc.assert_delete_allowed(db, page.id)

    category = product.category
    db.delete(product)
    db.commit()
    # The slot stays consumed. An upload spends a slot permanently; only a
    # product that FAILED on our side gets one back (system fault, not the
    # merchant's). Deleting to free a slot is exactly the loophole the cap
    # exists to close.
    return ok({"deleted_product_id": product_id, "category": category}, "Product deleted.")



@router.delete("/products")
def delete_all_products(
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    from app.modules.billing.services import page_account_service as _acc_svc
    _acc_svc.assert_delete_allowed(db, page.id)

    deleted = page_operator_repo.delete_all_products_for_page(db, page.id)
    db.commit()
    # Slots stay consumed — see delete_product above.
    return ok({"deleted_count": deleted}, f"Deleted {deleted} product(s).")


# ==================== SEARCH ====================
@router.post("/search")
@rate_limiting.limiter.limit(f"{rate_limiting.SEARCH_RATE_LIMIT_PER_CUSTOMER}/minute")
@rate_limiting.limiter.limit(f"{rate_limiting.SEARCH_RATE_LIMIT_PER_IP}/minute")
async def search_products(
    request: Request,
    query: str,
    category: Optional[str] = None,
    limit: int = 5,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    if not query or not query.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Query cannot be empty")

    result = await search.search_products(
        db=db,
        page_id=page.id,
        query=query,
        category=category,
        limit=limit,
    )
    return ok(result, "Search results retrieved.")


# ==================== INVENTORY / CACHE ====================
@router.get("/inventory/snapshot")
def get_inventory_snapshot(
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    return ok(inventory.get_inventory_snapshot(db, page.id), "Inventory snapshot retrieved.")


@router.get("/cache/stats")
def get_my_cache_stats(page: models.Page = Depends(auth.get_current_page)):
    return ok(cache.get_page_cache_stats(str(page.id)), "Cache stats retrieved.")


@router.post("/cache/clear")
def clear_my_cache(page: models.Page = Depends(auth.get_current_page)):
    cache.clear_page_cache(str(page.id))
    return ok(None, "Cache cleared.")
