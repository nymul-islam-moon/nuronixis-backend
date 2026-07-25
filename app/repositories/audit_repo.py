import uuid
from typing import List, Optional, Tuple
from sqlalchemy.orm import Session
from app import models


def create(db: Session, action: models.AdminAction) -> models.AdminAction:
    db.add(action)
    db.commit()
    db.refresh(action)
    return action


def list(db: Session, target_type: Optional[str] = None, target_id: Optional[str] = None,
         admin_id: Optional[uuid.UUID] = None, page: int = 1, size: int = 50) -> Tuple[int, List[models.AdminAction]]:
    q = db.query(models.AdminAction)
    if target_type:
        q = q.filter(models.AdminAction.target_type == target_type)
    if target_id:
        q = q.filter(models.AdminAction.target_id == target_id)
    if admin_id:
        q = q.filter(models.AdminAction.admin_id == admin_id)
    total = q.count()
    items = (
        q.order_by(models.AdminAction.created_at.desc())
        .offset((page - 1) * size)
        .limit(size)
        .all()
    )
    return total, items
