from typing import Optional, Tuple, List
from sqlalchemy.orm import Session
from app import models
from app.repositories import audit_repo


def record(db: Session, admin_id: int, action_type: str, target_type: str,
           target_id: str, details: Optional[dict] = None) -> models.AdminAction:
    action = models.AdminAction(
        admin_id=admin_id,
        action_type=action_type,
        target_type=target_type,
        target_id=str(target_id),
        action_details=details,
    )
    return audit_repo.create(db, action)


def list_actions(db: Session, target_type: Optional[str] = None, target_id: Optional[str] = None,
                 admin_id: Optional[int] = None, page: int = 1, size: int = 50
                 ) -> Tuple[int, List[models.AdminAction]]:
    return audit_repo.list(db, target_type=target_type, target_id=target_id,
                           admin_id=admin_id, page=page, size=size)
