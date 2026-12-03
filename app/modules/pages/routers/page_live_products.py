"""Page panel: live products, price/stock edits, search, inventory snapshot and cache — /api/page/*."""
"""Page routes — /page/*

Per-page operator endpoints. Authed via `auth.get_current_page` (PageBearer JWT
scheme). All data access is scoped to the authenticated Page — Products, Orders
and ConversationSessions all belong to a single Page, so a merchant with two
pages sees two independent catalogs and customer bases.
"""
import uuid
import time
import random
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.orm import Session

from app import models, schemas
from app.core import auth, cache, list_cache, rate_limiting
from app.modules.catalog.services.search import cascade as search
from app.modules.catalog.services.search import search_cache
from app.modules.customers.services import inventory
from app.core.database import get_db
from app.core.api_response import ApiResponse, ok, paginated
from app.core.list_query import ListParams, list_params
from app.modules.catalog.repositories import product_list_repo
from app.modules.pages.repositories import page_operator_repo
import logging

logger = logging.getLogger(__name__)


router = APIRouter(prefix="/api/page", tags=["page"])


# S8.C6 — /customer-profiles and /cart endpoints removed. Orders are the only
# customer-facing surface now; the S8.M9-M12 direct-order flow will replace
# the multi-item cart with a single-form checkout.


# ==================== PRODUCTS ====================
def _serialize_products(db: Session, page_id, items) -> list[dict]:
    """Product rows as the page panel shows them: the row, its product code, option code and pending pre-orders."""
    from app.modules.catalog.services import product_service, variant_service  # noqa: PLC0415
    pending_map = product_service.pending_quantity_map(db, page_id)
    codes = variant_service.codes_for(db, page_id, [p.group_key for p in items])
    items_out = []
    for p in items:
        row = schemas.ProductResponse.model_validate(p).model_dump(mode="json")
        row["code"] = codes.get(p.group_key)
        # the option's own code (P1012 for option 2 of P101); the product row shows `code`
        row["option_code"] = variant_service.option_code(row["code"], p.option_no) if p.option_no else None
        row["pending_order_qty"] = int(pending_map.get(p.id, 0))
        if row["pending_order_qty"] > 0:
            nxt = product_service.next_preorder_line(db, p.id)
            row["next_refill_qty"] = int(nxt.quantity) if nxt else None
        items_out.append(row)
    return items_out


@router.get("/products")
def list_products(
    params: ListParams = Depends(list_params),
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    """One page of the calling page's option rows (?offset&limit&q&sort&order; sort: created_at, product_name,
    price, stock). My Products uses /products/groups, which pages whole products."""
    items, total = page_operator_repo.list_products_page(db, page.id, params)
    return paginated(_serialize_products(db, page.id, items), total, params.offset, params.limit, "Products retrieved.")


@router.get("/products/groups", summary="My Products: one row per product, options inside")
def list_product_groups(
    params: ListParams = Depends(list_params),
    selling: str = Query("all", description="all | continue | hold | out"),
    page: models.Page = Depends(auth.get_current_page),
    db: Session = Depends(get_db),
):
    """One page of PRODUCTS (a product with its options is one item): ?offset&limit&q&sort&order&selling.
    Search is word by word over name, option values and category, or a product / option code (P101, P1012).
    Each item is {key, name, code, category, option_count, parent_matches, rows: [...]} with EVERY option
    of the product; a row carries `selling_match` (passes the selling filter) and `matches` (matches the search). `counts` (all products, ignoring the search) feed the stat cards."""
    def build() -> dict:
        keys, total = product_list_repo.list_groups(db, page.id, params, selling=selling)
        rows = product_list_repo.rows_for_groups(db, page.id, keys)
        serialized = _serialize_products(db, page.id, rows)
        for row, out in zip(rows, serialized):
            out["selling_match"] = product_list_repo.passes_selling(row, selling)
        words = product_list_repo.search_words(params.q)
        digits = product_list_repo.typed_code(params.q)

        def has_words(*parts) -> bool:
            text = " ".join(p for p in parts if p).lower()
            return all(w in text for w in words)

        by_key: dict[str, list[dict]] = {}
        for r in serialized:
            by_key.setdefault(r["group_key"] or r["id"], []).append(r)
        items = []
        for key in keys:
            group_rows = by_key.get(key, [])
            head = group_rows[0] if group_rows else {}
            code = next((r["code"] for r in group_rows if r["code"] is not None), None)
            parent_ok = bool(words) and (has_words(head.get("base_name") or head.get("product_name"), head.get("category"))
                                         or (digits is not None and code is not None and str(code) == digits))
            for r in group_rows:
                r["matches"] = (not words) or parent_ok or has_words(
                    r["product_name"], r["base_name"], r["category"], " ".join(str(v) for v in (r["variant_attrs"] or {}).values())
                ) or (digits is not None and digits in (str(r["option_code"]), str(r["code"]) if not r["option_code"] else ""))
            items.append({"key": key, "name": head.get("base_name") or head.get("product_name"), "code": code,
                          "category": head.get("category"), "option_count": len(group_rows), "parent_matches": parent_ok or not words, "rows": group_rows})
        response = paginated(items, total, params.offset, params.limit, "Products retrieved.")
        response.data["counts"] = product_list_repo.counts(db, page.id)
        return response.data

    # Page 1 of the default view is what the owner opens every time: served from Redis for a short while.
    data = list_cache.get_or_build("page-products-groups", "page", str(page.id), params, build,
                                   filters={"selling": selling}, ttl=30)
    return ok(data, "Products retrieved.")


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
                from app.modules.catalog.services import product_service  # noqa: PLC0415
                updated_product = page_operator_repo.get_product_by_id(db, product_id)
                promoted = 0
                if update.stock is not None:
                    promoted = inventory.promote_preorders(db, product_id)
                    if promoted:
                        updated_product = page_operator_repo.get_product_by_id(db, product_id)
                payload = schemas.ProductResponse.model_validate(updated_product).model_dump(mode="json")
                payload["pending_order_qty"] = int(product_service.pending_quantity_map(db, page.id).get(product_id, 0))
                if payload["pending_order_qty"] > 0:
                    nxt = product_service.next_preorder_line(db, product_id)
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
            logger.error(f"[PRICE_STOCK_UPDATE] Error: {e}")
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
