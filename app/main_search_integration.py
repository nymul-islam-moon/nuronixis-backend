"""Integration code for hybrid search and transactional inventory in main.py.

Add these imports to your main.py:
    from app import hybrid_search, inventory

Replace the existing /api/orders/{order_id}/confirm endpoint with this implementation.
Add a new /api/orders/{order_id}/confirm-batch endpoint for multi-item orders.
"""

import uuid
from fastapi import HTTPException, status, Depends
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from datetime import datetime
from decimal import Decimal

from app import models, auth, schemas, hybrid_search, inventory
from app.database import get_db
from app.messenger import send_text_message


# ============================================================================
# SEARCH INTEGRATION: Replace existing search_products() endpoint
# ============================================================================

@app.post("/api/search")
async def search_products_endpoint(
    query: str,
    category: Optional[str] = None,
    limit: int = 5,
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """Enterprise Hybrid Search with RRF & Cross-Encoder Reranking.

    Query Execution:
      1. Parallel sparse (FTS) + dense (semantic) searches
      2. Reciprocal Rank Fusion merges result sets
      3. Cross-Encoder reranks ambiguous results
      4. Final tier resolution (found/choose/none)

    Response includes:
      - results: Serialized products with RRF scores
      - tier: "found" (single winner), "choose" (multiple), "none" (no match)
      - cross_encoder_score: Semantic confidence [0,1] if available
    """
    if not query or not query.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Query cannot be empty"
        )

    result = await hybrid_search.search_products_hybrid(
        db=db,
        customer_id=customer.id,
        query=query,
        category=category,
        limit=limit
    )

    return result


# ============================================================================
# ORDER CONFIRMATION: Integrated with Transactional Inventory Management
# ============================================================================

@app.post("/api/orders/{order_id}/confirm", response_model=schemas.OrderResponse)
async def confirm_order_with_inventory(
    order_id: uuid.UUID,
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """Order Confirmation with Transactional Stock Deduction (ACID Compliant).

    Transaction Flow:
      1. Fetch order & verify ownership
      2. Check is_stock_management_active flag
      3. If enabled:
         a. BEGIN TRANSACTION
         b. Loop each OrderItem:
            - SELECT ... FOR UPDATE (acquire exclusive row lock)
            - Validate stock >= ordered_quantity
            - UPDATE stock = stock - quantity (atomic)
         c. COMMIT if all succeed, ROLLBACK if any fail
      4. Update order status = 'confirmed'
      5. Notify customer via Messenger

    Error Handling:
      - Stock insufficient → HTTP 400, full rollback
      - Lock timeout → HTTP 500, full rollback
      - Database error → HTTP 500, full rollback
    """
    # Fetch order and verify ownership
    row = _get_owned_order(db, order_id, customer.id)
    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )
    order, profile = row

    # Verify order is in pending state
    if order.status != "pending":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Only pending orders can be confirmed. Current status: {order.status}",
        )

    # Fetch merchant's stock management setting
    merchant = db.query(models.Customer).filter(
        models.Customer.id == customer.id
    ).first()

    is_stock_management_active = merchant and merchant.is_stock_management_active

    # ========== STOCK MANAGEMENT BRANCH ==========
    if is_stock_management_active:
        print(
            f"[ORDER_CONFIRM] Initiating transactional stock deduction for order {order_id}",
            flush=True
        )

        # Prepare items for batch validation
        items_to_deduct = [
            (str(item.product_id), item.quantity)
            for item in order.items
            if item.product_id
        ]

        if not items_to_deduct:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Order contains no valid products",
            )

        # Execute batch transactional deduction
        success, messages, failed_idx = inventory.validate_and_deduct_batch(
            db, items_to_deduct
        )

        if not success:
            error_detail = " | ".join(messages)
            print(
                f"[ORDER_CONFIRM] Stock validation FAILED for order {order_id}: {error_detail}",
                flush=True
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=error_detail,
            )

        print(
            f"[ORDER_CONFIRM] Stock deduction SUCCESS for order {order_id}: {len(items_to_deduct)} items",
            flush=True
        )

    # ========== ORDER STATUS UPDATE ==========
    order.status = "confirmed"
    order.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(order)

    # ========== CUSTOMER NOTIFICATION ==========
    page = _resolve_page(db, customer.id)
    if page:
        reply = ORDER_CONFIRMED_REPLY.format(product_name=order.product_name)
        await send_text_message(
            profile.psid,
            reply,
            page.meta_page_id,
            page.meta_page_access_token
        )
        print(
            f"[ORDER_CONFIRM] Order {order_id} confirmed & customer notified "
            f"(psid={profile.psid}, stock_mgmt={'enabled' if is_stock_management_active else 'disabled'})",
            flush=True
        )
    else:
        print(
            f"[ORDER_CONFIRM] Order {order_id} confirmed but NO PAGE connected, "
            f"customer NOT notified",
            flush=True
        )

    return _serialize_order(order, profile)


# ============================================================================
# NEW ENDPOINT: Batch Order Confirmation (Multiple Items)
# ============================================================================

@app.post("/api/orders/{order_id}/confirm-batch", response_model=schemas.OrderResponse)
async def confirm_order_batch(
    order_id: uuid.UUID,
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """Batch Order Confirmation: Atomic multi-item stock deduction.

    Optimized for:
      - Multi-item orders with all-or-nothing semantics
      - Preventing partial fulfillment on stock failure
      - Lock ordering (by product_id) to prevent deadlocks

    Returns: Full order details with all items confirmed.
    """
    row = _get_owned_order(db, order_id, customer.id)
    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )
    order, profile = row

    if order.status != "pending":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Only pending orders can be confirmed. Current status: {order.status}",
        )

    merchant = db.query(models.Customer).filter(
        models.Customer.id == customer.id
    ).first()

    is_stock_management_active = merchant and merchant.is_stock_management_active

    if is_stock_management_active:
        print(
            f"[ORDER_BATCH_CONFIRM] Processing {len(order.items)} items for order {order_id}",
            flush=True
        )

        items_to_deduct = [
            (str(item.product_id), item.quantity)
            for item in order.items
            if item.product_id
        ]

        if not items_to_deduct:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Order contains no valid products",
            )

        success, messages, failed_idx = inventory.validate_and_deduct_batch(db, items_to_deduct)

        if not success:
            error_detail = " | ".join(messages)
            print(
                f"[ORDER_BATCH_CONFIRM] Batch deduction FAILED at item {failed_idx}: {error_detail}",
                flush=True
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Stock validation failed: {error_detail}",
            )

        print(
            f"[ORDER_BATCH_CONFIRM] All {len(items_to_deduct)} items deducted successfully",
            flush=True
        )

    order.status = "confirmed"
    order.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(order)

    page = _resolve_page(db, customer.id)
    if page:
        reply = f"আপনার অর্ডার #{order_id} সফলভাবে নিশ্চিত হয়েছে! ✅"
        await send_text_message(
            profile.psid,
            reply,
            page.meta_page_id,
            page.meta_page_access_token
        )

    return _serialize_order(order, profile)


# ============================================================================
# NEW ENDPOINT: Inventory Snapshot (Admin/Owner)
# ============================================================================

@app.get("/api/inventory/snapshot")
def get_inventory_snapshot(
    limit: int = 100,
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """Get current inventory snapshot for the merchant.

    Returns: List of products with live stock levels.
    """
    products = inventory.get_inventory_snapshot(db, customer.id, limit)
    return {"count": len(products), "products": products}


# ============================================================================
# NEW ENDPOINT: Manual Stock Adjustment (Admin Only)
# ============================================================================

@app.post("/api/inventory/adjust/{product_id}")
def adjust_stock_manual(
    product_id: str,
    new_stock: int,
    reason: str = "manual_adjustment",
    customer: models.Customer = Depends(auth.get_current_customer),
    db: Session = Depends(get_db),
):
    """Manual stock adjustment (administrative operation).

    Use for:
      - Inventory corrections
      - Damage/loss adjustments
      - Return processing

    Note: This bypasses order flow and should only be used by admins.
    """
    # Verify product ownership
    product = db.query(models.Product).filter(
        models.Product.id == product_id,
        models.Product.customer_id == customer.id
    ).first()

    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found",
        )

    success, message = inventory.update_stock_manually(db, product_id, new_stock, reason)

    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=message,
        )

    return {"status": "success", "message": message, "product_id": product_id}


# ============================================================================
# HELPER: Existing functions (keep as-is)
# ============================================================================

def _get_owned_order(db: Session, order_id: uuid.UUID, customer_id):
    """Return (Order, CustomerProfile) for an order owned by this business."""
    return (
        db.query(models.Order, models.CustomerProfile)
        .join(
            models.CustomerProfile,
            models.Order.customer_profile_id == models.CustomerProfile.id
        )
        .filter(
            models.Order.id == order_id,
            models.CustomerProfile.business_customer_id == customer_id,
        )
        .first()
    )


def _resolve_page(db: Session, customer_id):
    """Get the merchant's Page row (holds Meta credentials)."""
    return db.query(models.Page).filter(
        models.Page.customer_id == customer_id
    ).first()


def _serialize_order(order: models.Order, profile: models.CustomerProfile) -> dict:
    """Flatten (Order, CustomerProfile) into OrderResponse shape."""
    items = [
        {
            "product_name": oi.product_name,
            "price": oi.price,
            "quantity": oi.quantity,
        }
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
