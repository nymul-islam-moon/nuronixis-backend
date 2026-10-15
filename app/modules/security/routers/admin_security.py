"""N68 — /api/admin/security/* : blocked IPs, allowlist, security log, settings."""
from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.schemas_admin import SecurityBlockCreate, SecurityAllowCreate, SecuritySettingsUpdate
from app.modules.security.services import security_service

router = APIRouter(prefix="/api/admin/security", tags=["admin-security"])
_ADMIN = auth.get_current_admin


@router.get("")
def overview(request: Request, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok({**security_service.summary(db), "your_ip": security_service.client_ip(request)}, "Security overview.")


@router.get("/blocked")
def list_blocked(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    items = security_service.list_blocked(db)
    return ok({"items": items, "count": len(items)}, "Blocked IPs.")


@router.post("/blocked")
def block(body: SecurityBlockCreate, request: Request, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    if body.ip == security_service.client_ip(request):
        from fastapi import HTTPException
        raise HTTPException(status_code=409, detail="That is your own IP — blocking it would lock you out.")
    row = security_service.block_ip(db, body.ip, reason="Blocked by an admin", source="admin", note=body.note)
    return ok(security_service.blocked_dict(row), "IP blocked.")


@router.delete("/blocked/{ip}")
def unblock(ip: str, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    done = security_service.unblock_ip(db, ip, by=admin.email)
    return ok({"ip": ip, "unblocked": done}, "IP unblocked." if done else "That IP was not blocked.")


@router.get("/allowlist")
def list_allowed(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    items = security_service.list_allowed(db)
    return ok({"items": items, "count": len(items)}, "Allowlisted IPs.")


@router.post("/allowlist")
def allow(body: SecurityAllowCreate, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    row = security_service.allow_ip(db, body.ip, note=body.note, by=admin.email)
    return ok(security_service.allowed_dict(row), "IP added to the allowlist.")


@router.delete("/allowlist/{ip}")
def disallow(ip: str, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    done = security_service.disallow_ip(db, ip, by=admin.email)
    return ok({"ip": ip, "removed": done}, "Removed from the allowlist." if done else "That IP was not on the allowlist.")


@router.get("/events")
def events(limit: int = Query(100, ge=1, le=500), kind: str | None = Query(None), ip: str | None = Query(None),
           admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    items = security_service.list_events(db, limit, kind, ip)
    return ok({"items": items, "count": len(items)}, "Security events.")


@router.put("/settings")
def update_settings(body: SecuritySettingsUpdate, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    value = security_service.set_max_failed(db, body.max_failed_logins)
    return ok({"max_failed_logins": value}, "Security settings saved.")
