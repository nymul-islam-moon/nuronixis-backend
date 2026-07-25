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

from fastapi import APIRouter, Depends, HTTPException, Request, Query, status
from sqlalchemy import func, case
from sqlalchemy.orm import Session

from app import auth, models, schemas, hybrid_search, inventory, cache, rate_limiting
from app.database import get_db
from app.messenger import send_text_message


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
        bp = models.BusinessProfile(page_id=page.id, business_name=page.page_name or "")
        db.add(bp)
        db.commit()
        db.refresh(bp)
    return bp


def _page_info_payload(page: models.Page, bp: models.BusinessProfile) -> dict:
    return {
        "page_name": page.page_name,
        "owner_name": bp.owner_name,
        "owner_phone": bp.owner_phone,
        "business_phone": bp.business_phone,
        "business_email": bp.business_email,
        "social_media": bp.social_media or {},
    }


def _business_info_payload(bp: models.BusinessProfile) -> dict:
    return {
        "business_address": bp.business_address,
        "delivery_charge_inside": float(bp.delivery_charge_inside) if bp.delivery_charge_inside is not None else None,
        "delivery_charge_outside": float(bp.delivery_charge_outside) if bp.delivery_charge_outside is not None else None,
        "max_delivery_days": bp.max_delivery_days,
        "accepted_payment_methods": bp.accepted_payment_methods or {},
        "cod": bool(bp.cod_enabled),
        "delivery_charge_required": bool(bp.delivery_available),
        "business_hours": bp.business_hours,
        "return_policy": bp.return_policy,
        "catalog_summary": bp.catalog_summary_bn,
        "catalog_summary_en": bp.catalog_summary_en,
        "is_stock_management_active": bool(bp.stock_management_enabled),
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
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid username or password.")
    if not page.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Page is deactivated. Contact admin.")
    cache.clear_customer_cache(str(page.customer_id))
    access_token = auth.create_access_token({"page_id": str(page.id), "type": "page"})
    return {"access_token": access_token, "token_type": "bearer"}


@router.get("/me")
def page_me(page: models.Page = Depends(auth.get_current_page)):
    return {
        "id": page.id,
        "customer_id": page.customer_id,
        "page_name": page.page_name,
        "page_username": page.page_username,
        "meta_page_id": page.meta_page_id,
        "is_meta_connected": page.is_meta_connected,
        "is_active": page.is_active,
        "llm_enabled": page.llm_enabled,
        "created_at": page.created_at,
    }


# ==================== PAGE INFO ====================
@router.get("/page-info", response_model=schemas.PageInfoResponse)
def get_page_info(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    bp = _get_or_create_business_profile(db, page)
    return _page_info_payload(page, bp)


@router.put("/page-info", response_model=schemas.PageInfoResponse)
def update_page_info(
    data: schemas.PageInfoUpdate,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    bp = _get_or_create_business_profile(db, page)
    for field, value in data.model_dump().items():
        if value is not None:
            setattr(bp, field, value)
    db.commit()
    db.refresh(bp)
    return _page_info_payload(page, bp)


# ==================== BUSINESS INFO ====================
@router.get("/business-info", response_model=schemas.BusinessInfoResponse)
def get_business_info(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    bp = _get_or_create_business_profile(db, page)
    return _business_info_payload(bp)


@router.put("/business-info", response_model=schemas.BusinessInfoResponse)
def update_business_info(
    data: schemas.BusinessInfoUpdate,
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    bp = _get_or_create_business_profile(db, page)
    field_map = {
        "cod": "cod_enabled",
        "delivery_charge_required": "delivery_available",
        "is_stock_management_active": "stock_management_enabled",
    }
    payload = data.model_dump()
    for field, value in payload.items():
        if value is None:
            continue
        target = field_map.get(field, field)
        if hasattr(bp, target):
            setattr(bp, target, value)
    db.commit()
    db.refresh(bp)
    return _business_info_payload(bp)


# ==================== MESSAGES (in-memory) ====================
@router.get("/messages")
def list_messages(page: models.Page = Depends(auth.get_current_page)):
    from app import main as _main  # avoid circular import at module load
    mine = [m for m in _main.RECENT_MESSAGES if m["page_id"] == page.meta_page_id]
    return {"count": len(mine), "messages": list(reversed(mine))}


@router.post("/messages")
def send_message(
    data: schemas.SendMessage,
    page: models.Page = Depends(auth.get_current_page),
):
    from app import main as _main
    result = _main.send_meta_message(page.meta_page_id, page.meta_page_access_token, data.recipient_psid, data.text)
    return {"status": "success", "sent_to": data.recipient_psid, "text": data.text, "meta_response": result}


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


@router.get("/orders", response_model=schemas.OrderListResponse)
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
    return {"count": len(orders), "orders": orders}


@router.post("/orders/{order_id}/confirm", response_model=schemas.OrderResponse)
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

    merchant = db.query(models.Customer).filter(models.Customer.id == page.customer_id).first()
    is_stock_management_active = merchant and getattr(merchant, "is_stock_management_active", False)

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
            print(f"[ORDER] Stock deduction confirmed for order_id={order.id} psid={profile.psid}", flush=True)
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
    print(f"[ORDER] Confirmed order_id={order.id} psid={profile.psid} — customer notified", flush=True)

    return _serialize_order(order, profile)


@router.post("/orders/{order_id}/spam", response_model=schemas.OrderResponse)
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
        print(f"[TRUST] Auto-disabled bot for psid={profile.psid} — trust_score reached {profile.trust_score}", flush=True)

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

    print(
        f"[ORDER] Rejected (spam) order_id={order.id} psid={profile.psid} "
        f"new_trust_score={profile.trust_score} bot_enabled={profile.bot_enabled}",
        flush=True,
    )
    return _serialize_order(order, profile)


@router.post("/orders/{order_id}/block", response_model=schemas.OrderResponse)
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

    print(f"[TRUST] Manually blocked psid={profile.psid} by page operator — bot_enabled=False", flush=True)
    return _serialize_order(order, profile)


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
    print(f"[ORDER] Deleted order_id={order_id}", flush=True)
    return {"deleted_order_id": order_id, "status": "deleted"}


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
    return {"count": len(result), "customer_profiles": result}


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

    print(f"[TRUST] Manually reset psid={profile.psid} by page operator — trust_score=0, bot_enabled=True", flush=True)
    return {
        "id": profile.id,
        "psid": profile.psid,
        "trust_score": profile.trust_score,
        "bot_enabled": profile.bot_enabled,
    }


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
        return {"cart": None, "message": "No active cart"}

    cutoff = datetime.utcnow() - timedelta(hours=12)
    if cart.last_item_added_at < cutoff:
        db.query(models.CartItem).filter(models.CartItem.cart_id == cart.id).delete()
        db.delete(cart)
        db.commit()
        return {"cart": None, "message": "No active cart"}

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

    return {
        "cart": {
            "id": cart.id,
            "customer_profile_id": cart.customer_profile_id,
            "items": item_list,
            "item_count": len(item_list),
            "grand_total": grand_total,
            "last_item_added_at": cart.last_item_added_at,
        },
        "message": "Active cart",
    }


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
        return {"summary": _build_products_summary(db, page.customer_id), "items": items_out}
    return items_out


@router.patch("/products/{product_id}/price-stock", response_model=schemas.ProductResponse)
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
                print(
                    f"[PRICE_STOCK_UPDATE] Product {product_id}: "
                    f"price={updated_product.price}, stock={updated_product.stock}, "
                    f"version={updated_product.version}",
                    flush=True,
                )
                return updated_product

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

    remaining = (
        db.query(models.Product)
        .filter(
            models.Product.customer_id == page.customer_id,
            models.Product.category == category,
            models.Product.id != product_id,
        )
        .count()
    )
    category_removed = False
    if remaining == 0:
        schema_row = (
            db.query(models.ProductSchema)
            .filter(models.ProductSchema.customer_id == page.customer_id)
            .first()
        )
        if schema_row and schema_row.schema and category in schema_row.schema:
            schema_data = dict(schema_row.schema)
            del schema_data[category]
            schema_row.schema = schema_data
            schema_row.updated_at = datetime.utcnow()
            category_removed = True

    db.commit()
    return {
        "status": "success",
        "message": "Product deleted",
        "deleted_product_id": product_id,
        "category": category,
        "category_removed": category_removed,
    }


@router.delete("/products")
def delete_all_products(
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    deleted = db.query(models.Product).filter(models.Product.customer_id == page.customer_id).delete()

    schema_cleared = False
    schema_row = (
        db.query(models.ProductSchema)
        .filter(models.ProductSchema.customer_id == page.customer_id)
        .first()
    )
    if schema_row:
        schema_row.schema = {}
        schema_row.updated_at = datetime.utcnow()
        schema_cleared = True

    db.commit()
    return {
        "status": "success",
        "message": f"Deleted {deleted} product(s)",
        "deleted_count": deleted,
        "schema_cleared": schema_cleared,
    }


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

    result = await hybrid_search.search_products_hybrid(
        db=db,
        customer_id=page.customer_id,
        query=query,
        category=category,
        limit=limit,
        enable_paid_llm_reranking=True,
    )
    return result


# ==================== INVENTORY / SCHEMA / CACHE ====================
@router.get("/inventory/snapshot")
def get_inventory_snapshot(
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    return inventory.get_inventory_snapshot(db, page.customer_id)


@router.get("/schema", response_model=schemas.SchemaResponse)
def get_schema(page: models.Page = Depends(auth.get_current_page), db: Session = Depends(get_db)):
    schema_row = (
        db.query(models.ProductSchema)
        .filter(models.ProductSchema.customer_id == page.customer_id)
        .first()
    )
    if not schema_row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No product schema yet — upload products first.",
        )
    return schema_row


@router.get("/cache/stats")
def get_my_cache_stats(page: models.Page = Depends(auth.get_current_page)):
    return cache.get_customer_cache_stats(str(page.customer_id))


@router.post("/cache/clear")
def clear_my_cache(page: models.Page = Depends(auth.get_current_page)):
    cache.clear_customer_cache(str(page.customer_id))
    return {"status": "cleared", "message": "Your cache has been cleared"}
