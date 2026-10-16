"""N69 — /api/admin/security/* : admin IP list + lock, security log, settings.
`public_router` holds the one public check the frontend uses."""
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.schemas_admin import SecurityAllowCreate, SecuritySettingsUpdate
from app.modules.security.services import security_service

router = APIRouter(prefix="/api/admin/security", tags=["admin-security"])
public_router = APIRouter(prefix="/api/security", tags=["security"])
_ADMIN = auth.get_current_admin


@public_router.get("/admin-access")
def admin_access(request: Request, db: Session = Depends(get_db)):
    return ok(security_service.access_status(db, request), "Admin access status.")


@router.get("")
def overview(request: Request, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok(security_service.summary(db, request), "Security overview.")


@router.get("/allowlist")
def list_allowed(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    items = security_service.list_allowed(db)
    return ok({"items": items, "count": len(items)}, "Admin IP list.")


@router.post("/allowlist")
def allow(body: SecurityAllowCreate, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    row = security_service.allow_ip(db, body.ip, note=body.note, hours=body.hours, by=admin.email)
    return ok(security_service.allowed_dict(row), "IP added to the admin IP list.")


@router.delete("/allowlist/{ip}")
def disallow(ip: str, request: Request, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    done = security_service.disallow_ip(db, ip, by=admin.email, caller_ip=security_service.client_ip(request))
    return ok({"ip": ip, "removed": done}, "Removed from the admin IP list." if done else "That IP was not on the list.")


@router.get("/events")
def events(limit: int = Query(100, ge=1, le=500), kind: str | None = Query(None), ip: str | None = Query(None),
           admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    items = security_service.list_events(db, limit, kind, ip)
    return ok({"items": items, "count": len(items)}, "Security events.")


@router.put("/settings")
def update_settings(body: SecuritySettingsUpdate, request: Request, admin: models.Admin = Depends(_ADMIN),
                    db: Session = Depends(get_db)):
    if body.max_failed_logins is None and body.admin_ip_lock is None:
        raise HTTPException(status_code=422, detail="Nothing to change.")
    if body.max_failed_logins is not None:
        security_service.set_max_failed(db, body.max_failed_logins)
    if body.admin_ip_lock is not None:
        security_service.set_admin_lock(db, body.admin_ip_lock, security_service.client_ip(request), by=admin.email)
    return ok({"max_failed_logins": security_service.max_failed(db),
               "admin_ip_lock": security_service.admin_lock_on(db)}, "Security settings saved.")
