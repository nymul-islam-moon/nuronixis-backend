"""Page routes — /page/*

Per-page operator endpoints. Authed via `auth.get_current_page` (PageBearer JWT
scheme). All data access is scoped to the authenticated Page — Products,
CustomerProfiles, Orders, and ConversationSessions all belong to a single Page,
so a merchant with two pages sees two independent catalogs and customer bases.
"""
import uuid
import time
import random
from decimal import Decimal
from datetime import datetime, timedelta
from typing import Optional
from app.shared.system_log import system_log  # SYSTEM_LOG

from fastapi import APIRouter, Depends, HTTPException, Request, Query, status
from sqlalchemy import func, case
from sqlalchemy.orm import Session

from app import models, schemas
from app.core import auth, cache, rate_limiting
from app.modules.catalog.services.search import cascade as search
from app.modules.customers.services import inventory
from app.core.database import get_db
from app.modules.bot.services.messenger import send_text_message
from app.modules.bot.services import recent_messages
from app.integrations.meta_graph import send_text_from_page
from app.core.api_response import ApiResponse, ok, paginated
from app.modules.pages.repositories import page_operator_repo


router = APIRouter(prefix="/api/page", tags=["page"])


ORDER_CONFIRMED_REPLY = (
    "আপনার পেমেন্ট নিশ্চিত হয়েছে! ✅\n"
    "{product_name} - আপনার অর্ডার প্রসেস করা হচ্ছে। ধন্যবাদ আমাদের সাথে থাকার জন্য! 😊"
)
ORDER_SPAM_REPLY = (
    "দুঃখিত, আপনার প্রদত্ত তথ্য যাচাই করা যায়নি। 😔 "
    "দয়া করে সঠিক তথ্য দিয়ে আবার অর্ডার ফর্মটি পূরণ করুন।"
)
TRUST_AUTO_DISABLE_THRESHOLD = Decimal("-3")


def _get_or_create_business_profile(db: Session, page: models.Page) -> models.BusinessProfile:
    bp = page_operator_repo.get_business_profile(db, page.id)
    if not bp:
        bp = models.BusinessProfile(page_id=page.id)
        db.add(bp)
        db.commit()
        db.refresh(bp)
    return bp


def _business_info_payload(bp: models.BusinessProfile) -> dict:
    return {
        "business_address": bp.business_address,
        "delivery_charge_default": float(bp.delivery_charge_default) if bp.delivery_charge_default is not None else None,
        "delivery_area_overrides": bp.delivery_area_overrides or [],
        "max_delivery_days": bp.max_delivery_days,
        "return_policy": bp.return_policy,
        "cod_enabled": bp.cod_enabled,
        "accepted_payment_methods": bp.accepted_payment_methods or [],
        "business_types": bp.business_types or [],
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
    updated_fields = list(data.model_dump(exclude_unset=True).keys())
    for field, value in data.model_dump(exclude_unset=True).items():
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
    # S4.M6 — opt-out check comes FIRST. An opted-out customer cannot be
    # messaged even inside the 24-h window.
    from app.modules.customers.services import customer_service
    if not customer_service.is_opted_in(db, page.id, data.recipient_psid):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Customer has opted out. You cannot send messages to this recipient.",
        )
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


# ==================== CUSTOMER OPT-IN / OPT-OUT (S4.M6) ====================
@router.post("/customers/{psid}/opt-out")
def customer_opt_out(psid: str,
                     page: models.Page = Depends(auth.get_current_page),
                     db: Session = Depends(get_db)):
    """Page owner removes a customer from message-tag / broadcast recipients."""
    from app.modules.customers.services import customer_service
    profile = customer_service.set_opt_status(db, page.id, psid, opted_in=False)
    system_log("customer_opt_out", page_id=str(page.id), psid=psid)
    return ok({
        "psid": profile.psid,
        "opted_in": profile.opted_in,
        "opted_out_at": profile.opted_out_at.isoformat() + "Z" if profile.opted_out_at else None,
    }, "Customer opted out.")


@router.post("/customers/{psid}/opt-in")
def customer_opt_in(psid: str,
                    page: models.Page = Depends(auth.get_current_page),
                    db: Session = Depends(get_db)):
    """Re-enable message-tag / broadcast eligibility for a customer."""
    from app.modules.customers.services import customer_service
    profile = customer_service.set_opt_status(db, page.id, psid, opted_in=True)
    system_log("customer_opt_in", page_id=str(page.id), psid=psid)
    return ok({
        "psid": profile.psid,
        "opted_in": profile.opted_in,
        "opted_out_at": None,
    }, "Customer opted in.")


# ==================== ORDERS ====================
def _serialize_order(order: models.Order, profile: models.CustomerProfile) -> dict:
    items = [
        {"product_name": oi.product_name, "price": oi.price, "quantity": oi.quantity}
        for oi in order.items
    ]
    return {
        "id": order.id,
        "customer_profile_id": order.customer_profile_id,
        "customer_psid": profile.psid,
        "customer_name": profile.name,
        "customer_phone": profile.phone,
        "customer_address": profile.address,
        "items": items,
        "total_price": order.total_price,
        "delivery_zone": order.delivery_zone,
        "delivery_charge": order.delivery_charge,
        "transaction_id": order.transaction_id,
        "status": order.status,
        "trust_score": profile.trust_score,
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
    rows = page_operator_repo.list_orders_for_page(db, page.id, status=status_filter)
    orders = [_serialize_order(o, p) for o, p in rows]
    return ok({"count": len(orders), "orders": orders}, "Orders retrieved.")


@router.post("/orders/{order_id}/confirm", response_model=ApiResponse)
async def confirm_order(
    order_id: uuid.UUID,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    row = _get_owned_order(db, order_id, page.id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    order, profile = row

    if order.status != "pending":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Only pending orders can be confirmed, current status: {order.status}",
        )

    bp = page_operator_repo.get_business_profile(db, page.id)
    is_stock_management_active = bool(bp and bp.stock_management_enabled)

    if is_stock_management_active:
        try:
            for order_item in order.items:
                if order_item.product_id:
                    locked_product = page_operator_repo.lock_product_for_update(db, order_item.product_id)
                    if not locked_product:
                        db.rollback()
                        raise HTTPException(
                            status_code=status.HTTP_404_NOT_FOUND,
                            detail="Product not found for order item",
                        )
                    if locked_product.stock < order_item.quantity:
                        db.rollback()
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=(f"Insufficient stock for {locked_product.product_name}. "
                                    f"Available: {locked_product.stock}, Requested: {order_item.quantity}"),
                        )
                    locked_product.stock -= order_item.quantity
                    db.add(locked_product)

            order.status = "confirmed"
            order.updated_at = datetime.utcnow()
            db.commit()
        except HTTPException:
            raise
        except Exception as e:
            db.rollback()
            print(f"[ORDER ERROR] Stock deduction failed for order_id={order.id}: {e}", flush=True)
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                                detail=f"Order confirmation failed: {str(e)}")
    else:
        order.status = "confirmed"
        order.updated_at = datetime.utcnow()
        db.commit()

    db.refresh(order)

    reply = ORDER_CONFIRMED_REPLY.format(product_name=order.product_name)
    await send_text_message(profile.psid, reply, page.meta_page_id, page.meta_page_access_token)

    return ok(_serialize_order(order, profile), "Order confirmed.")


@router.post("/orders/{order_id}/spam", response_model=ApiResponse)
async def spam_order(
    order_id: uuid.UUID,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    row = _get_owned_order(db, order_id, page.id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    order, profile = row

    if order.status != "pending":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Only pending orders can be rejected, current status: {order.status}",
        )

    order.status = "rejected"
    order.updated_at = datetime.utcnow()

    current = Decimal(str(profile.trust_score if profile.trust_score is not None else 0))
    profile.trust_score = current - Decimal("1")

    was_enabled = bool(profile.bot_enabled)
    if was_enabled and profile.trust_score <= TRUST_AUTO_DISABLE_THRESHOLD:
        profile.bot_enabled = False

    db.commit()
    db.refresh(order)
    db.refresh(profile)

    if profile.bot_enabled:
        fresh_draft = models.Order(
            customer_profile_id=profile.id,
            product_id=order.product_id,
            product_name=order.product_name,
            price=order.price,
            status="draft",
        )
        db.add(fresh_draft)

        session_row = page_operator_repo.find_session(db, profile.psid, page.id)
        if session_row:
            session_row.phase = "checkout"
            session_row.awaiting_cancel_confirmation = False
        db.commit()

        await send_text_message(profile.psid, ORDER_SPAM_REPLY, page.meta_page_id, page.meta_page_access_token)

    return ok(_serialize_order(order, profile), "Order marked as spam.")


@router.post("/orders/{order_id}/block", response_model=ApiResponse)
def block_order(
    order_id: uuid.UUID,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    row = _get_owned_order(db, order_id, page.id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    order, profile = row

    profile.bot_enabled = False
    order.status = "rejected"
    order.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(order)
    db.refresh(profile)

    return ok(_serialize_order(order, profile), "Order blocked.")


@router.delete("/orders/{order_id}")
def delete_order(
    order_id: uuid.UUID,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    row = _get_owned_order(db, order_id, page.id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    order, _profile = row
    db.delete(order)
    db.commit()
    return ok({"deleted_order_id": order_id}, "Order deleted.")


# ==================== CUSTOMER PROFILES ====================
@router.get("/customer-profiles")
def list_customer_profiles(
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    profiles = page_operator_repo.list_profiles_for_page(db, page.id)
    result = []
    for p in profiles:
        order_count = page_operator_repo.count_orders_for_profile(db, p.id)
        result.append({
            "id": p.id,
            "psid": p.psid,
            "name": p.name,
            "phone": p.phone,
            "trust_score": p.trust_score,
            "bot_enabled": p.bot_enabled,
            "order_count": order_count,
        })
    return paginated(result, len(result), 0, len(result), "Customer profiles retrieved.")


@router.post("/customer-profiles/{profile_id}/reset")
def reset_customer_profile(
    profile_id: uuid.UUID,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    profile = page_operator_repo.find_profile_for_page(db, profile_id, page.id)
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer profile not found")

    profile.trust_score = 0
    profile.bot_enabled = True
    db.commit()
    db.refresh(profile)

    return ok(
        {
            "id": profile.id,
            "psid": profile.psid,
            "trust_score": profile.trust_score,
            "bot_enabled": profile.bot_enabled,
        },
        "Customer profile reset.",
    )


# ==================== CART ====================
@router.get("/cart/{profile_id}")
def get_cart(
    profile_id: uuid.UUID,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    profile = page_operator_repo.find_profile_for_page(db, profile_id, page.id)
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer profile not found")

    cart = page_operator_repo.find_cart_for_profile(db, profile_id)
    if not cart:
        return ok({"cart": None}, "No active cart.")

    cutoff = datetime.utcnow() - timedelta(hours=12)
    if cart.last_item_added_at < cutoff:
        page_operator_repo.delete_cart_items(db, cart.id)
        db.delete(cart)
        db.commit()
        return ok({"cart": None}, "No active cart.")

    items = page_operator_repo.list_cart_items(db, cart.id)
    item_list = [
        {
            "id": item.id,
            "product_id": item.product_id,
            "product_name": item.product_name,
            "price": float(item.price),
            "quantity": item.quantity,
            "line_total": float(item.price * item.quantity),
        }
        for item in items
    ]
    grand_total = sum(float(item.price * item.quantity) for item in items)

    return ok(
        {
            "cart": {
                "id": cart.id,
                "customer_profile_id": cart.customer_profile_id,
                "items": item_list,
                "item_count": len(item_list),
                "grand_total": grand_total,
                "last_item_added_at": cart.last_item_added_at,
            },
        },
        "Cart retrieved.",
    )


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
    items = page_operator_repo.list_products_for_page(db, page.id, offset=skip, limit=limit)
    items_out = [schemas.ProductResponse.model_validate(p).model_dump(mode="json") for p in items]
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
    if update.price is None and update.stock is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one of 'price' or 'stock' must be provided",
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
            new_stock = update.stock if update.stock is not None else product.stock

            rows_updated = page_operator_repo.update_price_stock_optimistic(
                db,
                product_id=product_id,
                current_version=current_version,
                new_price=new_price,
                new_stock=new_stock,
            )
            db.commit()

            if rows_updated == 1:
                updated_product = page_operator_repo.get_product_by_id(db, product_id)
                return ok(schemas.ProductResponse.model_validate(updated_product), "Product updated.")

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

    category = product.category
    db.delete(product)
    db.commit()
    return ok({"deleted_product_id": product_id, "category": category}, "Product deleted.")



@router.delete("/products")
def delete_all_products(
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    deleted = page_operator_repo.delete_all_products_for_page(db, page.id)
    db.commit()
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
