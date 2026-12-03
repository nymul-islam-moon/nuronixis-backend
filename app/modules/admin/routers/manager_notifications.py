"""Manager: the Notifications bell and page — /api/manager/notifications (a manager sees only their own)."""
from __future__ import annotations

from app.core import auth
from app.modules.admin.routers.notification_routes import make_router
from app.modules.admin.services import notification_service

router = make_router(prefix="/api/manager/notifications", tag="manager-notifications",
                     account=auth.get_current_manager, who_of=lambda m: notification_service.manager(m.id),
                     ticket_kind="manager-notifications")
