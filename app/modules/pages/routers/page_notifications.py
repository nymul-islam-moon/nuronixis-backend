"""Page owner: the Notifications bell and page — /api/page/notifications (only this Page's own)."""
from __future__ import annotations

from app.core import auth
from app.modules.admin.routers.notification_routes import make_router
from app.modules.admin.services import notification_service

router = make_router(prefix="/api/page/notifications", tag="page-notifications",
                     account=auth.get_current_page, who_of=lambda page: notification_service.page_owner(page.id),
                     ticket_kind="page-notifications")
