"""What a manager is allowed to see of a Page: names, connection and subscription status, products.

Deliberately a short list. No costs, profit, tokens, customers, orders, conversations or settings.
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy.orm import Session

from app import models
from app.modules.billing.services import bundle_pack_service, page_account_service
from app.modules.catalog.services import product_service, variant_service
from app.modules.pages.services import bot_switch_service, page_service


def _subscription(db: Session, page_id: uuid.UUID) -> dict:
    acc = page_account_service.get_for_page(db, page_id)
    if acc is None:
        return {"state": "none", "pack": None, "paid_until": None, "days_left": 0,
                "messages_left": 0, "products_used": 0, "products_total": 0}
    d = page_account_service.as_out_dict(acc, db)
    left = 0
    if acc.server_paid_until:
        left = max(0, (acc.server_paid_until - datetime.utcnow()).days)
    return {
        "state": str(getattr(d["subscription_state"], "value", d["subscription_state"])),
        "pack": d["bundle_pack_name"],
        "paid_until": acc.server_paid_until.isoformat() + "Z" if acc.server_paid_until else None,
        "days_left": left,
        "messages_left": d["messages_remaining"],
        "products_used": d["product_slots_used"],
        "products_total": d["product_slots_purchased"],
    }


def page_row(db: Session, p: models.Page) -> dict:
    sub = _subscription(db, p.id)
    return {
        "id": str(p.id), "page_name": p.page_name, "page_username": p.page_username,
        "profile_picture_url": page_service.profile_picture_url(p),
        "is_meta_connected": bool(p.is_meta_connected),
        "bot": bot_switch_service.state(p, "manager"),
        "subscription_state": sub["state"], "days_left": sub["days_left"],
        "created_at": p.created_at.isoformat() + "Z" if p.created_at else None,
    }


def page_detail(db: Session, p: models.Page) -> dict:
    return {
        **page_row(db, p),
        "meta_page_id": p.meta_page_id if p.is_meta_connected else None,
        "business": ({"name": p.meta_business_name, "verification_status": p.meta_business_verification_status}
                     if p.meta_business_id else None),
        "products": product_service.count_products_for_page(db, p.id),
        "subscription": _subscription(db, p.id),
    }


def products(db: Session, page_id: uuid.UUID, offset: int, limit: int) -> dict:
    rows = product_service.list_page_products(db, page_id, offset=offset, limit=limit)
    codes = variant_service.codes_for(db, page_id, [r.group_key for r in rows])
    items = [{
        "id": str(r.id), "name": r.product_name, "category": r.category,
        "base_name": r.base_name or r.product_name, "variant_attrs": r.variant_attrs or {},
        "group_key": r.group_key, "code": codes.get(r.group_key),
        "price": float(r.price) if r.price is not None else None,
        "discount_price": float(r.discount_price) if r.discount_price is not None else None,
        "stock": r.stock,
        "status": str(getattr(r.review_status, "value", r.review_status)),
    } for r in rows]
    return {"items": items, "total": product_service.count_products_for_page(db, page_id),
            "offset": offset, "limit": limit}


def packages(db: Session) -> list[dict]:
    items, _ = bundle_pack_service.list_packs_paginated(db, 0, 100, only_active=True)
    return [{"code": p.code, "name": p.name, "price_bdt": p.price_bdt, "duration_days": p.duration_days,
             "base_messages": p.base_messages, "max_products": p.max_products, "description": p.description}
            for p in items]
