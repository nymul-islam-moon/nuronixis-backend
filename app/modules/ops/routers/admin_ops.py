"""System Monitor admin actions — /api/admin/ops/* (N50).

Admin JWT only: an access token can never manage tokens, change the log
budget or start a cleanup.
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.core.api_response import ok
from app.core.database import get_db
from app.modules.ops.repositories import ops_repo
from app.modules.ops.services import host_bridge, log_maintenance, token_service
from app.schemas_admin import OpsSettingsUpdate, OpsTokenCreate, OpsTokenRegenerate

router = APIRouter(prefix="/api/admin/ops", tags=["admin:ops"])
_ADMIN = auth.get_current_admin


# ── Access tokens ──────────────────────────────────────────────────────────

@router.get("/tokens")
def list_tokens(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    items = [token_service.to_dict(t) for t in token_service.list_all(db)]
    return ok({"items": items, "count": len(items)}, "Access tokens listed.")


@router.post("/tokens")
def create_token(body: OpsTokenCreate, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    token, raw = token_service.create(db, body.name, body.scope, body.expires_in_hours, body.max_calls)
    return ok({**token_service.to_dict(token), "token": raw},
              "Access token created. Copy it now — it will not be shown again.")


@router.post("/tokens/{token_id}/regenerate")
def regenerate_token(token_id: uuid.UUID, body: OpsTokenRegenerate | None = None,
                     admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    token, raw = token_service.regenerate(db, token_id, body.expires_in_hours if body else None)
    return ok({**token_service.to_dict(token), "token": raw},
              "Token regenerated. The old token no longer works. Copy the new one now.")


@router.post("/tokens/{token_id}/revoke")
def revoke_token(token_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    return ok(token_service.to_dict(token_service.revoke(db, token_id)), "Token revoked.")


@router.delete("/tokens/{token_id}")
def delete_token(token_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    token_service.delete(db, token_id)
    return ok({"id": str(token_id)}, "Token deleted.")


@router.get("/tokens/{token_id}/access-log")
def token_access_log(token_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    items = token_service.access_log(db, token_id)
    return ok({"items": items, "count": len(items)}, "Token access log.")


# ── Settings + cleanup ─────────────────────────────────────────────────────

@router.put("/settings")
def update_settings(body: OpsSettingsUpdate, admin: models.Admin = Depends(_ADMIN),
                    db: Session = Depends(get_db)):
    log_maintenance.set_budget_percent(db, body.log_budget_percent)
    return ok(log_maintenance.budget(db), f"Log budget set to {body.log_budget_percent:g}% of the disk.")


@router.post("/cleanup")
def start_cleanup(admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    """Trim logs now (app side) and ask the host helper to clear Docker build
    cache + dangling images (it picks the request up within a minute)."""
    logs = log_maintenance.run(db)
    host = host_bridge.host_status()
    request = host_bridge.request_cleanup()
    message = ("Cleanup started. Docker cleanup runs on the server within a minute."
               if host["agent"] == "ok" else
               "Logs were trimmed. Docker cleanup is waiting: the host helper is not running on the server.")
    return ok({"logs": logs, "request": request, "host_agent": host["agent"]}, message)


@router.delete("/errors/{error_id}")
def dismiss_error(error_id: uuid.UUID, admin: models.Admin = Depends(_ADMIN), db: Session = Depends(get_db)):
    if not ops_repo.delete_error(db, error_id):
        raise HTTPException(status_code=404, detail="Error not found.")
    return ok({"id": str(error_id)}, "Error dismissed.")
