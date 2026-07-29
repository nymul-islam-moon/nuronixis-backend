import uuid
from typing import List, Optional, Tuple
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import models
from app.repositories import plan_repo
from app.schemas_admin import PlanCreate, PlanUpdate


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
