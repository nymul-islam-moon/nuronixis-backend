"""Cost-log service — cross-module read helpers so other modules never
import from modules.billing.repositories.cost_log_repo directly
(module-boundary rule 2)."""
import uuid
from sqlalchemy.orm import Session
from app import models
from app.modules.billing.repositories import cost_log_repo


def list_for_page(db: Session, page_id: uuid.UUID, offset: int, limit: int) -> list[models.CostLog]:
    return cost_log_repo.list_for_page(db, page_id, offset, limit)


def count_for_page(db: Session, page_id: uuid.UUID) -> int:
    return cost_log_repo.count_for_page(db, page_id)
