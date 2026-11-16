"""Super admin: the Notifications bell and page — /api/admin/notifications."""
from __future__ import annotations

from app.core import auth
from app.modules.admin.repositories.notification_repo import ADMIN
from app.modules.admin.routers.notification_routes import make_router

router = make_router(prefix="/api/admin/notifications", tag="admin-notifications",
                     account=auth.get_current_admin, who_of=lambda admin: ADMIN,
                     ticket_kind="admin-notifications")
