import uuid
from typing import List, Optional, Tuple
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import models
from app.repositories import plan_repo
from app.schemas_admin import PlanCreate, PlanUpdate


# Master-plan section 11: shared capability bullets shown on every tier.
# Differentiation between tiers is caps + price, not features.
_DEFAULT_FEATURES = [
    "LLM-enriched product descriptions",
    "Semantic vector search (pgvector, 1536-dim)",
    "Hybrid keyword + semantic retrieval (RRF fusion)",
    "LLM listwise reranking for top-1 accuracy",
    "Product recommendations (You Might Also Like)",
    "Bangla + English + Banglish query support",
    "24/7 Facebook Messenger bot",
]

# Six default plans from master-plan sections 11.1 (Balanced) + 11.2 (High-Message).
# Each of the three tiers has two flavors at the same price — merchants trade
# catalog size for chat headroom without changing tier.
# 30-day cycle. BDT price expressed in integer cents.
_DEFAULT_PLANS = [
    # Starter — 3,999 BDT
    {"code": "starter_balanced", "display_name": "Starter — Balanced", "tier": "starter",
     "price_cents": 399900, "duration_days": 30, "product_cap": 100, "message_cap": 20000,
     "description": "Up to 100 products and about 20,000 customer messages per month. Best fit for small catalogs with steady traffic."},
    {"code": "starter_high_message", "display_name": "Starter — High-Message", "tier": "starter",
     "price_cents": 399900, "duration_days": 30, "product_cap": 50, "message_cap": 30000,
     "description": "Same price as Starter Balanced — trade catalog size for 50% more monthly messages. Great for chatty audiences with small catalogs."},

    # Growth — 7,999 BDT
    {"code": "growth_balanced", "display_name": "Growth — Balanced", "tier": "growth",
     "price_cents": 799900, "duration_days": 30, "product_cap": 500, "message_cap": 50000,
     "description": "Up to 500 products and about 50,000 customer messages per month. The mid-tier default for growing shops."},
    {"code": "growth_high_message", "display_name": "Growth — High-Message", "tier": "growth",
     "price_cents": 799900, "duration_days": 30, "product_cap": 250, "message_cap": 75000,
     "description": "Same price as Growth Balanced — trade catalog size for 50% more monthly messages."},

    # Business — 14,999 BDT
    {"code": "business_balanced", "display_name": "Business — Balanced", "tier": "business",
     "price_cents": 1499900, "duration_days": 30, "product_cap": 1000, "message_cap": 120000,
     "description": "Up to 1,000 products and about 120,000 customer messages per month. Top tier for high-volume merchants."},
    {"code": "business_high_message", "display_name": "Business — High-Message", "tier": "business",
     "price_cents": 1499900, "duration_days": 30, "product_cap": 500, "message_cap": 180000,
     "description": "Same price as Business Balanced — trade catalog size for 50% more monthly messages."},
]


def seed_default_plans(db: Session) -> int:
    """Insert-if-missing the six default plans from master-plan sections 11.1 + 11.2.
    Idempotent: uses `code` as the natural key. Returns the number of rows inserted."""
    inserted = 0
    for spec in _DEFAULT_PLANS:
        exists = db.query(models.Plan).filter(models.Plan.code == spec["code"]).first()
        if exists:
            continue
        db.add(models.Plan(
            code=spec["code"],
            display_name=spec["display_name"],
            tier=spec["tier"],
            price_cents=spec["price_cents"],
            currency="BDT",
            duration_days=spec["duration_days"],
            product_cap=spec["product_cap"],
            message_cap=spec["message_cap"],
            description=spec["description"],
            features=list(_DEFAULT_FEATURES),
            is_active=True,
        ))
        inserted += 1
    if inserted:
        db.commit()
    return inserted


def list_plans(db: Session, only_active: bool = False):
    return plan_repo.list_active(db) if only_active else plan_repo.list_all(db)


def list_plans_paginated(
    db: Session, offset: int, limit: int,
    search: Optional[str] = None, only_active: bool = False
) -> Tuple[List[models.Plan], int]:
    items = plan_repo.list_paginated(db, offset, limit, search, only_active)
    total = plan_repo.count_filtered(db, search, only_active)
    return items, total


def get_plan(db: Session, plan_id: uuid.UUID) -> models.Plan:
    p = plan_repo.get_by_id(db, plan_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")
    return p


def create_plan(db: Session, data: PlanCreate) -> models.Plan:
    plan = models.Plan(**data.model_dump())
    return plan_repo.create(db, plan)


def update_plan(db: Session, plan_id: uuid.UUID, data: PlanUpdate) -> models.Plan:
    plan = get_plan(db, plan_id)
    return plan_repo.update(db, plan, data.model_dump(exclude_unset=True))


def deactivate_plan(db: Session, plan_id: uuid.UUID) -> models.Plan:
    plan = get_plan(db, plan_id)
    return plan_repo.deactivate(db, plan)


def delete_plan(db: Session, plan_id: uuid.UUID, admin: models.Admin) -> None:
    """Hard delete. Refuses if any subscription (any status) references the plan,
    since subscriptions carry billing/audit history that must remain readable."""
    plan = get_plan(db, plan_id)
    ref_count = plan_repo.subscription_count(db, plan_id)
    if ref_count > 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot hard-delete plan '{plan.code}': {ref_count} subscription(s) "
                "still reference it. Use DELETE /admin/plans/{id} to deactivate instead."
            ),
        )
    plan_repo.delete(db, plan)
