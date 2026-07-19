from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import models
from app.repositories import plan_repo
from app.schemas_admin import PlanCreate, PlanUpdate


def list_plans(db: Session, only_active: bool = False):
    return plan_repo.list_active(db) if only_active else plan_repo.list_all(db)


def get_plan(db: Session, plan_id: int) -> models.Plan:
    p = plan_repo.get_by_id(db, plan_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")
    return p


def create_plan(db: Session, data: PlanCreate) -> models.Plan:
    if plan_repo.get_by_code(db, data.code):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Plan code '{data.code}' already exists",
        )
    plan = models.Plan(**data.model_dump())
    return plan_repo.create(db, plan)


def update_plan(db: Session, plan_id: int, data: PlanUpdate) -> models.Plan:
    plan = get_plan(db, plan_id)
    return plan_repo.update(db, plan, data.model_dump(exclude_unset=True))


def deactivate_plan(db: Session, plan_id: int) -> models.Plan:
    plan = get_plan(db, plan_id)
    return plan_repo.deactivate(db, plan)
