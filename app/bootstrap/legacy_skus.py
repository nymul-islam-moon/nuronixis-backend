"""Legacy 3-SKU model seed (S5.M1).

DELETE-TARGET for S6.C1 (S6-CLEANUP subsection). This entire file goes away
once the BundlePack refactor is verified end-to-end — see plan Appendix F.11.

Until then, this seed runs alongside subscription.py so both models coexist.
Idempotent — only inserts rows whose `code` isn't already present.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app import models


_SERVER_TIERS: list[dict] = [
    {"code": "tier_basic",      "display_name": "Basic",      "catalog_max":   100, "price_cents":   99000, "duration_days": 30, "description": "Up to 100 products, 30 days."},
    {"code": "tier_growth",     "display_name": "Growth",     "catalog_max":   500, "price_cents":  199000, "duration_days": 30, "description": "Up to 500 products, 30 days."},
    {"code": "tier_pro",        "display_name": "Pro",        "catalog_max":  2000, "price_cents":  499000, "duration_days": 30, "description": "Up to 2 000 products, 30 days."},
    {"code": "tier_enterprise", "display_name": "Enterprise", "catalog_max": 10000, "price_cents": 1499000, "duration_days": 30, "description": "Up to 10 000 products, 30 days."},
]

_PRODUCT_PACKS: list[dict] = [
    {"code": "pack_products_50",   "display_name": "50 products",     "product_slots":   50, "price_cents":   25000, "description": "One-time top-up of 50 upload slots."},
    {"code": "pack_products_200",  "display_name": "200 products",    "product_slots":  200, "price_cents":   75000, "description": "One-time top-up of 200 upload slots."},
    {"code": "pack_products_1000", "display_name": "1 000 products",  "product_slots": 1000, "price_cents":  250000, "description": "One-time top-up of 1 000 upload slots."},
    {"code": "pack_products_5000", "display_name": "5 000 products",  "product_slots": 5000, "price_cents": 1000000, "description": "One-time top-up of 5 000 upload slots."},
]

_MESSAGE_PACKS: list[dict] = [
    {"code": "msg_starter",    "display_name": "Starter — 5 k messages",     "messages":   5000, "price_cents":  15000, "description": "5 000 messenger sends. Stackable."},
    {"code": "msg_growth",     "display_name": "Growth — 20 k messages",     "messages":  20000, "price_cents":  50000, "description": "20 000 messenger sends. Stackable."},
    {"code": "msg_pro",        "display_name": "Pro — 100 k messages",       "messages": 100000, "price_cents": 200000, "description": "100 000 messenger sends. Stackable."},
    {"code": "msg_enterprise", "display_name": "Enterprise — 500 k messages", "messages":500000, "price_cents": 800000, "description": "500 000 messenger sends. Stackable."},
]


def seed_legacy_skus(db: Session) -> None:
    added = 0
    for row in _SERVER_TIERS:
        if not db.query(models.ServerAccessTier).filter_by(code=row["code"]).first():
            db.add(models.ServerAccessTier(**row))
            added += 1
    for row in _PRODUCT_PACKS:
        if not db.query(models.ProductPack).filter_by(code=row["code"]).first():
            db.add(models.ProductPack(**row))
            added += 1
    for row in _MESSAGE_PACKS:
        if not db.query(models.MessagePack).filter_by(code=row["code"]).first():
            db.add(models.MessagePack(**row))
            added += 1
    if added:
        db.commit()
        print(f"[bootstrap.legacy_skus] added {added} row(s).")
    else:
        print("[bootstrap.legacy_skus] nothing to add — all rows already present.")
