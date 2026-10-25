"""What the AI is told about this customer and shop for one message.

Everything comes from the database for THIS page and THIS customer. Stock is
never given as a number — only "in_stock" / "preorder" / "out_of_stock" — so
the AI cannot repeat it to a customer.
"""
from __future__ import annotations

from app.integrations import chat_memory
from app.modules.bot.messages import msg  # noqa: F401  (kept for symmetry with other bot modules)
from app.modules.bot.services.messenger.cart import _get_cart
from app.modules.catalog.services import product_service, stock_service
from app.modules.customers.services import order_lookup
from app.modules.pages.services.business_types import build_description

MAX_CANDIDATES = 8


def availability_of(stock, backorder_on: bool) -> str:
    if int(stock or 0) > 0:
        return "in_stock"
    return "preorder" if backorder_on else "out_of_stock"


def _pay_price(p: dict):
    """What the customer pays: the discount price when it is lower than the price."""
    pr = float(p["price"]) if p.get("price") is not None else None
    dp = float(p["discount_price"]) if p.get("discount_price") is not None else None
    return dp if dp is not None and dp > 0 and (pr is None or dp < pr) else pr


def product_view(p: dict, backorder_on: bool) -> dict:
    """A product as the AI sees it: ids, name, prices, availability — no stock count."""
    return {
        "id": str(p["id"]),
        "name": p.get("product_name"),
        "category": p.get("category"),
        "price": float(p["price"]) if p.get("price") is not None else None,
        "discount_price": float(p["discount_price"]) if p.get("discount_price") is not None else None,
        "pay_price": _pay_price(p),
        "availability": availability_of(p.get("stock"), backorder_on),
    }


def _shown_views(db, page, session_row, backorder_on: bool) -> list[dict]:
    """Products shown in the last replies, re-read from the database so price and
    availability are current and held / removed products drop out."""
    stored = (session_row.last_search_results if session_row and session_row.last_search_results else [])
    rows = product_service.sellable_by_ids(db, page.id, [str(p.get("id")) for p in stored if p.get("id")])
    out = []
    for r in rows:
        if stock_service.classify_availability(r, backorder_on) == "hold":
            continue
        out.append(product_view({
            "id": r.id, "product_name": r.product_name, "category": r.category,
            "price": r.price, "discount_price": r.discount_price, "stock": r.stock,
        }, backorder_on))
    return out


def build(db, page, session_row, text: str, candidates: list[dict], backorder_on: bool,
          level: str = "normal") -> tuple[dict, set[str]]:
    """Return (context for the AI, the set of product ids the AI may use)."""
    bp = page.business_profile
    cart = [
        {"id": str(c.get("id")), "name": c.get("product_name"), "qty": int(c.get("qty") or 1)}
        for c in _get_cart(session_row)
    ]
    shown = _shown_views(db, page, session_row, backorder_on)
    cand = [product_view(p, backorder_on) for p in candidates[:MAX_CANDIDATES]]
    last = order_lookup.latest_order_section(db, page.id, session_row.psid) if session_row else None

    context = {
        "shop": {
            "name": page.page_name or page.page_username,
            "sells": build_description(bp.business_types or [], "en") if bp else None,
            "cash_on_delivery": bool(bp and bp.cod_enabled),
            "preorder_when_out_of_stock": backorder_on,
        },
        "recent_turns": [
            {"who": t.get("role"), "text": t.get("text")}
            for t in chat_memory.get_turns(page.id, session_row.psid)[-6:]
        ] if session_row else [],
        "cart": cart,
        "shown": shown,
        "candidates": cand,
        "latest_order_status": getattr(last, "status", None) and str(getattr(last.status, "value", last.status)),
        "customer_level": level,
        "message": text,
    }
    allowed = {c["id"] for c in cart} | {s["id"] for s in shown} | {c["id"] for c in cand}
    return context, allowed
