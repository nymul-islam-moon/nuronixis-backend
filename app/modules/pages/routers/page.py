"""Page routes — /page/*

Per-page operator endpoints. Authed via `auth.get_current_page` (PageBearer JWT
scheme). All data access is scoped to the authenticated Page — Products, Orders
and ConversationSessions all belong to a single Page, so a merchant with two
pages sees two independent catalogs and customer bases.
"""
import asyncio
import uuid
import time
import random
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Query, status
from sqlalchemy import func, case
from sqlalchemy.orm import Session

from app import models, schemas
from app.core import auth, cache, rate_limiting
from app.modules.catalog.services.search import cascade as search
from app.modules.catalog.services.search import search_cache
from app.modules.customers.services import inventory, orders
from app.core.database import get_db
from app.modules.bot.services.messenger import send_text_message
from app.modules.bot.services import recent_messages
from app.integrations.meta_graph import MetaTokenError, describe_token_error, send_text_from_page
from app.constants import OrderStatus, ConversationPhase
from app.core.api_response import ApiResponse, ok, paginated
from app.modules.pages.repositories import page_operator_repo
from app.modules.pages.services import order_notice
from app.modules.pages.services import address_fields as _addr_fields
from app.modules.pages.services import page_service
from app.modules.ops.services import qa_access
from app.modules.pages.services import profile_picture_service
from app.modules.bot.messages import msg as bot_msg


router = APIRouter(prefix="/api/page", tags=["page"])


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
        "cod_enabled": bp.cod_enabled,
        "accepted_payment_methods": bp.accepted_payment_methods or [],
        "business_types": bp.business_types or [],
        "address_field_config": _addr_fields.normalize_config(bp.address_field_config),
        "backorder_enabled": bp.backorder_enabled,
        "backorder_extra_days": bp.backorder_extra_days,
        "remember_customers": bp.remember_customers,
        "terms_accepted": bp.terms_accepted,
        "terms_accepted_at": bp.terms_accepted_at,
    }


# ==================== AUTH ====================
@router.get("/me")
def page_me(background_tasks: BackgroundTasks, page: models.Page = Depends(auth.get_current_page)):
    # Pages connected before N61 have no stored photo yet: fetch it in the
    # background (throttled by profile_picture_checked_at) so this call stays fast.
    if profile_picture_service.needs_refresh(page):
        background_tasks.add_task(profile_picture_service.refresh_in_background, page.id)
    return ok(
        {
            "id": page.id,
            "page_name": page.page_name,
            "profile_picture_url": page_service.profile_picture_url(page),
            "page_username": page.page_username,
            "meta_page_id": page.meta_page_id,
            "is_meta_connected": page.is_meta_connected,
            "llm_enabled": page.llm_enabled,
            "meta_connected_via": page.meta_connected_via,
            "meta_disconnect_reason": page.meta_disconnect_reason,
            "meta_disconnected_at": page.meta_disconnected_at,
            "created_at": page.created_at,
        },
        "Page profile retrieved.",
    )


# ==================== CONNECT FACEBOOK PAGE (Facebook Login for Business) ====================
@router.get("/meta/oauth/start")
def meta_oauth_start(page: models.Page = Depends(auth.get_current_page)):
    """URL of Meta's login dialog; the frontend sends the browser there."""
    from app.modules.pages.services import meta_oauth_service
    return ok({"url": meta_oauth_service.start_url(page)}, "Facebook login URL created.")


@router.get("/meta/oauth/selection")
def meta_oauth_selection(sid: str = Query(...), page: models.Page = Depends(auth.get_current_page)):
    """Pages the owner can choose from after logging in (no tokens)."""
    from app.modules.pages.services import meta_oauth_service
    return ok({"pages": meta_oauth_service.list_selection(sid, page)}, "Facebook Pages retrieved.")


@router.post("/meta/oauth/select")
def meta_oauth_select(data: schemas.MetaPageSelect, page: models.Page = Depends(auth.get_current_page),
                      db: Session = Depends(get_db)):
    from app.modules.pages.services import meta_oauth_service
    result = meta_oauth_service.select_page(db, page, data.selection_id, data.meta_page_id)
    return ok(result, "Facebook Page connected." if result["status"] == "connected" else "Facebook Page not connected.")


@router.post("/meta/disconnect")
def meta_disconnect(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    """Owner disconnects their Facebook Page (unsubscribe + erase credentials)."""
    result = page_service.disconnect_meta_for_page(db, page)
    return ok(result, result.get("message", "Facebook Page disconnected."))


@router.get("/me/delete-request")
def my_delete_request(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    from app.modules.pages.services import deletion_request_service as svc
    return ok(svc.payload(svc.get_for_page(db, page.id)), "Deletion request status.")


@router.post("/me/delete-request")
def create_delete_request(request: Request, page: models.Page = Depends(auth.get_current_page),
                          db: Session = Depends(get_db)):
    from app.modules.pages.services import deletion_request_service as svc
    qa_access.guard_test_target(request, db, page_id=page.id)
    return ok(svc.payload(svc.request(db, page.id)), "Your deletion request was sent. We will review it.")


@router.delete("/me/delete-request")
def cancel_delete_request(request: Request, page: models.Page = Depends(auth.get_current_page),
                          db: Session = Depends(get_db)):
    from app.modules.pages.services import deletion_request_service as svc
    qa_access.guard_test_target(request, db, page_id=page.id)
    svc.cancel(db, page.id)
    return ok({"status": "none"}, "Deletion request cancelled.")


@router.post("/me/delete-account")
@rate_limiting.limiter.limit(rate_limiting.LOGIN_RATE_LIMIT)
def delete_my_account(request: Request, data: schemas.PageAccountDelete,
                      page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    """Owner deletes their own account and ALL of its data (products, orders, customers,
    business profile, subscription, Meta connection). Needs the password and the Page name."""
    qa_access.guard_test_target(request, db, page_id=page.id)     # a QA token can never delete a Page
    page_service.delete_own_account(db, page, data.password, data.confirm_name)
    return ok(None, "Your account and all of its data were deleted.")


# ==================== MY ACCOUNT ====================
@router.get("/me/account", response_model=ApiResponse)
def my_account(page: models.Page = Depends(auth.get_current_page),
               db: Session = Depends(get_db)):
    """Page-owner account information."""
    payload = {
        "page_id": str(page.id),
        "page_name": page.page_name,
        "profile_picture_url": page_service.profile_picture_url(page),
        "page_username": page.page_username,
        "page_description": page.page_description,
        "llm_enabled": page.llm_enabled,
        "is_meta_connected": page.is_meta_connected,
        "meta_connected_via": page.meta_connected_via,
        "meta_disconnect_reason": page.meta_disconnect_reason,
        "meta_disconnected_at": page.meta_disconnected_at,
    }
    return ok(payload, "Account overview retrieved.")


# ==================== BUSINESS INFO ====================
# Single endpoint answers every business question an end customer might ask
# (location, delivery, payment, business types).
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
    if "address_field_config" in payload:
        try:
            payload["address_field_config"] = _addr_fields.validate_config(
                payload["address_field_config"]
            )
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    # Terms gate: if the profile hasn't accepted yet, the payload must set
    # terms_accepted=True. Once accepted, further saves don't need to re-tick.
    incoming_terms = payload.get("terms_accepted")
    if not bp.terms_accepted and incoming_terms is not True:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You must accept the Terms & Conditions to save your business profile.",
        )
    if incoming_terms is True and not bp.terms_accepted:
        bp.terms_accepted_at = datetime.utcnow()
    for field, value in payload.items():
        if hasattr(bp, field):
            setattr(bp, field, value)
    db.commit()
    db.refresh(bp)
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
    try:
        result = send_text_from_page(page.meta_page_id, page.meta_page_access_token,
                                     data.recipient_psid, data.text, message_tag=tag_to_use)
    except MetaTokenError as exc:
        page_service.mark_meta_disconnected(page.meta_page_id, describe_token_error(exc.code, exc.subcode), db=db)
        raise
    return ok({
        "sent_to": data.recipient_psid,
        "text": data.text,
        "message_tag": tag_to_use,
        "meta_response": result,
    }, "Message sent.")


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


def _serialize_section(order: models.Order, product_stocks: dict) -> dict:
    """Serialize one section (normal or preorder) under a group. For
    preorder sections we attach current per-line stock + a `can_convert`
    flag so the UI can gate the Convert button without a second call."""
    items = [
        {"product_name": oi.product_name, "price": oi.price, "quantity": oi.quantity}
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
                     window_seconds: Optional[int]) -> dict:
    """Serialize an OrderGroup with its sections nested underneath."""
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
        "cleanup_at": group.cleanup_at,
        "normal_confirmed_at": group.normal_confirmed_at,
        "created_at": group.created_at,
        "updated_at": group.updated_at,
        "messaging_window_remaining_seconds": window_seconds,
        "sections": [_serialize_section(s, product_stocks) for s in group.sections],
    }


@router.get("/orders", response_model=ApiResponse)
def list_orders(
    status_filter: Optional[str] = Query(None, alias="status"),
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    """List OrderGroups for the page. If `status` is given, only groups
    with at least one section in that status are returned; sections of
    other statuses on the same group still appear underneath.
    """
    from app.modules.bot.services import intent as bot_intent
    groups = page_operator_repo.list_groups_for_page(
        db, page.id, section_status=status_filter,
    )
    # Bulk-load stock for every preorder line in the payload so we can
    # decide `can_convert` per section without N+1 queries.
    pids = {
        oi.product_id
        for g in groups for sec in g.sections for oi in sec.items
        if sec.section == "preorder" and oi.product_id
    }
    stock_by_pid: dict = {}
    if pids:
        rows = (
            db.query(models.Product.id, models.Product.stock)
            .filter(models.Product.id.in_(pids))
            .all()
        )
        stock_by_pid = {pid: int(stock or 0) for pid, stock in rows}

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
        payload.append(_serialize_group(g, stock_by_pid, window_seconds))

    return ok({"count": len(payload), "groups": payload}, "Orders retrieved.")


# ==================== PAGE-OWNER APPROVAL ====================
async def _notify_customer(db, page: models.Page, group: models.OrderGroup, message: str) -> bool:
    """Send `message` to the group's PSID iff we're inside the Meta 24-h
    window. Returns True if sent, False if blocked or send failed."""
    from app.modules.bot.services import intent as bot_intent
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
        return True
    except Exception as exc:
        print(f"[notify] send failed group={group.id} err={exc}", flush=True)
        return False


@router.post("/orders/{order_id}/approve", response_model=ApiResponse)
async def approve_section(
    request: Request,
    order_id: uuid.UUID,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    """Approve one section under an OrderGroup. The section stays as
    `confirmed` (with its products and quantities) so the owner can still
    view the order; the 24h cleanup sweep removes the whole group later."""
    from app.modules.customers.services import order_review
    qa_access.guard_test_target(request, db, page_id=page.id, order_id=order_id)
    order = order_review.approve_for_page(db, order_id, page.id)
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found or not in awaiting_admin_review state.",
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
    outbound = f"{header}\n\n{_form_header}\n\n{_form_body}"
    notified = await _notify_customer(db, page, group, outbound)
    return ok(
        {"id": str(order_id), "group_id": str(group.id), "notified": notified},
        "Payment correction requested — customer notified.",
    )


@router.delete("/orders/{order_id}", response_model=ApiResponse)
def delete_order(
    order_id: uuid.UUID,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    """Owner-initiated full delete: order + order_items + matching
    customer_checkout_info row (only the row this order created; a
    returning customer's prior row is untouched)."""
    from app.modules.customers.services import order_review
    ok_deleted = order_review.delete_order(db, order_id, page.id)
    if not ok_deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    return ok({"deleted_order_id": str(order_id)}, "Order deleted.")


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
    from app.modules.catalog.services import variant_service
    codes = variant_service.codes_for(db, page.id, [p.group_key for p in items])
    items_out = []
    for p in items:
        row = schemas.ProductResponse.model_validate(p).model_dump(mode="json")
        row["code"] = codes.get(p.group_key)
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
            old_stock = int(product.stock or 0)
            new_price = update.price if update.price is not None else product.price
            new_discount_price = update.discount_price if update.discount_price is not None else product.discount_price
            new_stock = update.stock if update.stock is not None else product.stock
            new_post_link = update.post_link if update.post_link is not None else product.post_link

            if new_discount_price is not None and new_price is not None and float(new_discount_price) >= float(new_price):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="discount_price must be less than price",
                )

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
                # Search results carry price + stock — drop this page's cache
                # so the bot doesn't quote the old values for 10 minutes.
                search_cache.invalidate_page(str(page.id))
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
                # Restocked from 0 → tell customers waiting for it (after
                # preorders took their share, and only if some stock is left).
                payload["notified_customers"] = 0
                if old_stock <= 0 and int(updated_product.stock or 0) > 0:
                    from app.modules.catalog.services import stock_service
                    payload["notified_customers"] = stock_service.notify_if_back_in_stock(db, page, updated_product)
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
    search_cache.invalidate_page(str(page.id))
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
    search_cache.invalidate_page(str(page.id))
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
    from app.modules.catalog.services import variant_service
    result = {**result, "groups": variant_service.group_for_display(db, page.id, list(result.get("results") or []))}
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
