"""Page routes — /page/*

Per-page operator endpoints. Authed via `auth.get_current_page` (PageBearer JWT
scheme). All data access is scoped to the authenticated Page and, transitively,
to `page.customer_id` for customer-scoped tables (products, customer_profiles,
orders, schema).

Migrated from the old `/api/*` (customer-scoped) endpoints in main.py — same
logic, re-scoped so a page operator only sees data for the page they logged in
to.
"""
import uuid
import time
import random
from decimal import Decimal
from datetime import datetime, timedelta
from typing import Optional
from app.system_log import system_log  # SYSTEM_LOG

from fastapi import APIRouter, Depends, HTTPException, Request, Query, status
from sqlalchemy import func, case
from sqlalchemy.orm import Session

from app import auth, models, schemas, search, inventory, cache, rate_limiting
from app.database import get_db
from app.messenger import send_text_message
from app.api_response import ApiResponse, ok, paginated


router = APIRouter(prefix="/page", tags=["page"])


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
    bp = (
        db.query(models.BusinessProfile)
        .filter(models.BusinessProfile.page_id == page.id)
        .first()
    )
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
        "catalog_summary_bn": bp.catalog_summary_bn,
        "catalog_summary_en": bp.catalog_summary_en,
    }


# ==================== AUTH ====================
@router.post("/login")
def page_login(credentials: schemas.PageLogin, db: Session = Depends(get_db)):
    page = (
        db.query(models.Page)
        .filter(models.Page.page_username == credentials.page_username)
        .first()
    )
    if not page or not auth.verify_password(credentials.page_password, page.page_password_hash):
        system_log("page_login", result="fail", page_username=credentials.page_username, reason="bad_credentials")  # SYSTEM_LOG
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid username or password.")
    if not page.is_active:
        system_log("page_login", result="fail", page_username=credentials.page_username, reason="deactivated")  # SYSTEM_LOG
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Page is deactivated. Contact admin.")
    cache.clear_customer_cache(str(page.customer_id))
    access_token = auth.create_access_token({"page_id": str(page.id), "type": "page"})
    system_log("page_login", result="success", page_id=str(page.id), page_username=page.page_username)  # SYSTEM_LOG
    return ok({"access_token": access_token, "token_type": "bearer"}, "Login successful.")


@router.get("/me")
def page_me(page: models.Page = Depends(auth.get_current_page)):
    return ok(
        {
            "id": page.id,
            "customer_id": page.customer_id,
            "page_name": page.page_name,
            "page_username": page.page_username,
            "meta_page_id": page.meta_page_id,
            "is_meta_connected": page.is_meta_connected,
            "is_active": page.is_active,
            "llm_enabled": page.llm_enabled,
            "created_at": page.created_at,
        },
        "Page profile retrieved.",
    )


# ==================== MY ACCOUNT (SKU balances + costs) ====================
@router.get("/me/account", response_model=ApiResponse)
def my_account(page: models.Page = Depends(auth.get_current_page),
               db: Session = Depends(get_db)):
    """Page-owner dashboard — server tier + product slots used/remaining +
    message balance + catalog status. See master plan section 12."""
    from app.services_admin import page_account_service
    from app.repositories import cost_log_repo, purchase_repo
    acc = page_account_service.get_or_ensure(db, page.id)
    page_account_service.refresh_status(acc)
    db.commit()
    payload = page_account_service.as_out_dict(acc)
    payload["server_tier"] = None
    if acc.server_tier:
        payload["server_tier"] = {
            "id": acc.server_tier.id,
            "code": acc.server_tier.code,
            "display_name": acc.server_tier.display_name,
            "catalog_max": acc.server_tier.catalog_max,
            "price_cents": acc.server_tier.price_cents,
        }
    payload["costs"] = cost_log_repo.sum_for_page(db, page.id)
    payload["recent_purchases"] = [
        {"id": p.id, "sku_type": p.sku_type, "amount_paid_cents": p.amount_paid_cents,
         "granted_product_slots": p.granted_product_slots,
         "granted_messages": p.granted_messages,
         "granted_server_days": p.granted_server_days,
         "created_at": p.created_at}
        for p in purchase_repo.list_for_page(db, page.id, 0, 10)
    ]
    return ok(payload, "Account overview retrieved.")


@router.get("/me/costs", response_model=ApiResponse)
def my_costs(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=500),
             page: models.Page = Depends(auth.get_current_page),
             db: Session = Depends(get_db)):
    """Page-owner sees their own cost logs."""
    from app.repositories import cost_log_repo
    from app.schemas_admin import CostLogOut
    items = cost_log_repo.list_for_page(db, page.id, offset, limit)
    total = cost_log_repo.count_for_page(db, page.id)
    out = [CostLogOut.model_validate(c).model_dump() for c in items]
    return paginated(out, total, offset, limit, "Cost logs retrieved.")


# ==================== BUSINESS INFO ====================
# Single endpoint answers every business question an end customer might ask
# (location, delivery, return policy, payment). catalog_summary_bn/en are
# auto-generated by the product-upload flow and read-only here.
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
    from app import main as _main  # avoid circular import at module load
    mine = [m for m in _main.RECENT_MESSAGES if m["page_id"] == page.meta_page_id]
    return ok({"count": len(mine), "messages": list(reversed(mine))}, "Messages retrieved.")


@router.post("/messages")
def send_message(
    data: schemas.SendMessage,
    page: models.Page = Depends(auth.get_current_page),
):
    from app import main as _main
    result = _main.send_meta_message(page.meta_page_id, page.meta_page_access_token, data.recipient_psid, data.text)
    return ok({"sent_to": data.recipient_psid, "text": data.text, "meta_response": result}, "Message sent.")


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


def _get_owned_order(db: Session, order_id: uuid.UUID, customer_id):
    return (
        db.query(models.Order, models.CustomerProfile)
        .join(models.CustomerProfile, models.Order.customer_profile_id == models.CustomerProfile.id)
        .filter(
            models.Order.id == order_id,
            models.CustomerProfile.business_customer_id == customer_id,
        )
        .first()
    )


@router.get("/orders", response_model=ApiResponse)
def list_orders(
    status_filter: Optional[str] = Query(None, alias="status"),
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    q = (
        db.query(models.Order, models.CustomerProfile)
        .join(models.CustomerProfile, models.Order.customer_profile_id == models.CustomerProfile.id)
        .filter(models.CustomerProfile.business_customer_id == page.customer_id)
    )
    if status_filter:
        q = q.filter(models.Order.status == status_filter)
    rows = q.order_by(models.Order.created_at.desc()).all()
    orders = [_serialize_order(o, p) for o, p in rows]
    return ok({"count": len(orders), "orders": orders}, "Orders retrieved.")


@router.post("/orders/{order_id}/confirm", response_model=ApiResponse)
async def confirm_order(
    order_id: uuid.UUID,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    row = _get_owned_order(db, order_id, page.customer_id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    order, profile = row

    if order.status != "pending":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Only pending orders can be confirmed, current status: {order.status}",
        )

    bp = db.query(models.BusinessProfile).filter(models.BusinessProfile.page_id == page.id).first()
    is_stock_management_active = bool(bp and bp.stock_management_enabled)

    if is_stock_management_active:
        try:
            for order_item in order.items:
                if order_item.product_id:
                    locked_product = (
                        db.query(models.Product)
                        .filter(models.Product.id == order_item.product_id)
                        .with_for_update()
                        .first()
                    )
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
    row = _get_owned_order(db, order_id, page.customer_id)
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

        session_row = (
            db.query(models.ConversationSession)
            .filter(
                models.ConversationSession.psid == profile.psid,
                models.ConversationSession.page_id == page.meta_page_id,
            )
            .first()
        )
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
    row = _get_owned_order(db, order_id, page.customer_id)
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
    row = _get_owned_order(db, order_id, page.customer_id)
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
    profiles = (
        db.query(models.CustomerProfile)
        .filter(models.CustomerProfile.business_customer_id == page.customer_id)
        .order_by(models.CustomerProfile.id)
        .all()
    )
    result = []
    for p in profiles:
        order_count = db.query(models.Order).filter(models.Order.customer_profile_id == p.id).count()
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
    profile = (
        db.query(models.CustomerProfile)
        .filter(
            models.CustomerProfile.id == profile_id,
            models.CustomerProfile.business_customer_id == page.customer_id,
        )
        .first()
    )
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
    profile = (
        db.query(models.CustomerProfile)
        .filter(
            models.CustomerProfile.id == profile_id,
            models.CustomerProfile.business_customer_id == page.customer_id,
        )
        .first()
    )
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer profile not found")

    cart = db.query(models.Cart).filter(models.Cart.customer_profile_id == profile_id).first()
    if not cart:
        return ok({"cart": None}, "No active cart.")

    cutoff = datetime.utcnow() - timedelta(hours=12)
    if cart.last_item_added_at < cutoff:
        db.query(models.CartItem).filter(models.CartItem.cart_id == cart.id).delete()
        db.delete(cart)
        db.commit()
        return ok({"cart": None}, "No active cart.")

    items = db.query(models.CartItem).filter(models.CartItem.cart_id == cart.id).all()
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
def _build_products_summary(db: Session, customer_id) -> dict:
    """Catalog overview for a customer: totals, stock health, active promos,
    per-category counts, last-upload timestamp. Two SQL round-trips."""
    P = models.Product
    scope = db.query(P).filter(P.customer_id == customer_id)

    row = (
        scope.with_entities(
            func.count(P.id).label("total_products"),
            func.count(func.distinct(P.category)).label("total_categories"),
            func.sum(case((P.stock > 0, 1), else_=0)).label("in_stock_count"),
            func.sum(case((P.stock == 0, 1), else_=0)).label("out_of_stock_count"),
            func.sum(case(((P.discount_price.isnot(None)) & (P.discount_price < P.price), 1), else_=0)).label("on_discount_count"),
            func.max(P.created_at).label("last_upload_at"),
        )
        .one()
    )
    categories = (
        scope.with_entities(P.category, func.count(P.id).label("count"))
        .group_by(P.category)
        .order_by(func.count(P.id).desc(), P.category.asc())
        .all()
    )
    return {
        "total_products": int(row.total_products or 0),
        "total_categories": int(row.total_categories or 0),
        "in_stock_count": int(row.in_stock_count or 0),
        "out_of_stock_count": int(row.out_of_stock_count or 0),
        "on_discount_count": int(row.on_discount_count or 0),
        "last_upload_at": row.last_upload_at.isoformat() + "Z" if row.last_upload_at else None,
        "categories": [{"name": c.category, "count": int(c.count)} for c in categories],
    }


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
    items = (
        db.query(models.Product)
        .filter(models.Product.customer_id == page.customer_id)
        .order_by(models.Product.created_at, models.Product.id)
        .offset(skip)
        .limit(limit)
        .all()
    )
    items_out = [schemas.ProductResponse.model_validate(p).model_dump(mode="json") for p in items]
    if include_summary:
        return ok({"summary": _build_products_summary(db, page.customer_id), "items": items_out}, "Products retrieved.")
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
            product = (
                db.query(models.Product)
                .filter(
                    models.Product.id == product_id,
                    models.Product.customer_id == page.customer_id,
                )
                .first()
            )
            if not product:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Product not found",
                )

            current_version = product.version
            new_price = update.price if update.price is not None else product.price
            new_stock = update.stock if update.stock is not None else product.stock

            rows_updated = (
                db.query(models.Product)
                .filter(
                    models.Product.id == product_id,
                    models.Product.version == current_version,
                )
                .update({
                    models.Product.price: new_price,
                    models.Product.stock: new_stock,
                    models.Product.version: current_version + 1,
                    models.Product.updated_at: datetime.utcnow(),
                })
            )
            db.commit()

            if rows_updated == 1:
                updated_product = (
                    db.query(models.Product)
                    .filter(models.Product.id == product_id)
                    .first()
                )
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
    product = (
        db.query(models.Product)
        .filter(models.Product.id == product_id, models.Product.customer_id == page.customer_id)
        .first()
    )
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
    deleted = db.query(models.Product).filter(models.Product.customer_id == page.customer_id).delete()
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
        customer_id=page.customer_id,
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
    return ok(inventory.get_inventory_snapshot(db, page.customer_id), "Inventory snapshot retrieved.")


@router.get("/cache/stats")
def get_my_cache_stats(page: models.Page = Depends(auth.get_current_page)):
    return ok(cache.get_customer_cache_stats(str(page.customer_id)), "Cache stats retrieved.")


@router.post("/cache/clear")
def clear_my_cache(page: models.Page = Depends(auth.get_current_page)):
    cache.clear_customer_cache(str(page.customer_id))
    return ok(None, "Cache cleared.")
