"""Super admin: the Notifications bell — /api/admin/notifications."""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.modules.admin.services import notification_service as svc

router = APIRouter(prefix="/api/admin/notifications", tags=["admin-notifications"])
_ADMIN = auth.get_current_admin


@router.get("")
def list_notifications(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    items = svc.list_all(db)
    return ok({"items": items, "count": len(items)}, "Notifications retrieved.")


@router.delete("")
def delete_all_notifications(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok({"deleted": svc.delete_all(db)}, "Notifications cleared.")


@router.delete("/{notification_id}")
def delete_notification(notification_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN),
                        db: Session = Depends(get_db)):
    svc.delete_one(db, notification_id)
    return ok({"id": str(notification_id)}, "Notification deleted.")
