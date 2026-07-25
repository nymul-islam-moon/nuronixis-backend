import uuid
from decimal import Decimal
from datetime import datetime, date
from typing import Any, Optional, Tuple, List
from sqlalchemy.orm import Session
from app import models
from app.repositories import audit_repo


def _json_safe(value: Any) -> Any:
    """Recursively coerce values into JSON-serializable primitives so the JSONB
    column never chokes on UUIDs, Decimals, or datetimes."""
    if isinstance(value, (uuid.UUID, Decimal)):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def record(db: Session, admin_id: uuid.UUID, action_type: str, target_type: str,
           target_id: str, details: Optional[dict] = None) -> models.AdminAction:
    action = models.AdminAction(
        admin_id=admin_id,
        action_type=action_type,
        target_type=target_type,
        target_id=str(target_id),
        action_details=_json_safe(details) if details is not None else None,
    )
    return audit_repo.create(db, action)


def list_actions(db: Session, target_type: Optional[str] = None, target_id: Optional[str] = None,
                 admin_id: Optional[uuid.UUID] = None, page: int = 1, size: int = 50
                 ) -> Tuple[int, List[models.AdminAction]]:
    return audit_repo.list(db, target_type=target_type, target_id=target_id,
                           admin_id=admin_id, page=page, size=size)
