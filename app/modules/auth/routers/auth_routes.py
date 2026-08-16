"""Authentication Routes - /api/auth/*

Handles admin + page operator login and JWT refresh.
Page password reset moved to the admin router (see admin.py:
POST /api/admin/pages/{id}/reset-password) per the S2.M2 pivot — email
flow removed, admin now generates + hands the new password over manually.
"""
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app import models, schemas
from app.core import auth, cache
from app.core.database import get_db
from app.core.rate_limiting import limiter, LOGIN_RATE_LIMIT
from app.modules.auth.services import auth_service
from app.modules.pages.services import page_service
from app.core.api_response import ok
from app.shared.system_log import system_log


def _issue_token_pair(payload: dict) -> dict:
    """S2.M3 — every successful login returns a matched access + refresh pair."""
    access = auth.create_access_token(payload)
    refresh, _, _ = auth.create_refresh_token(payload)
    return {"access_token": access, "refresh_token": refresh, "token_type": "bearer"}


router = APIRouter(prefix="/api/auth", tags=["auth"])


# ==================== ADMIN LOGIN ====================
@router.post("/admin/login")
@limiter.limit(LOGIN_RATE_LIMIT)
def admin_login(request: Request, credentials: schemas.AdminLogin, db: Session = Depends(get_db)):
    try:
        admin = auth_service.admin_login(db, credentials.email, credentials.password)
    except Exception as exc:
        system_log("admin_login", result="fail", email=credentials.email, error=str(exc))
        raise
    tokens = _issue_token_pair({"email": admin.email, "type": "admin"})
    system_log("admin_login", result="success", email=admin.email)
    return ok(tokens, "Login successful.")


# ==================== PAGE OWNER LOGIN ====================
@router.post("/page/login")
@limiter.limit(LOGIN_RATE_LIMIT)
def page_login(request: Request, credentials: schemas.PageLogin, db: Session = Depends(get_db)):
    page = page_service.get_page_by_username(db, credentials.page_username)
    if not page or not auth.verify_password(credentials.page_password, page.page_password_hash):
        system_log("page_login", result="fail", page_username=credentials.page_username, reason="bad_credentials")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid username or password.")
    cache.clear_page_cache(str(page.id))
    tokens = _issue_token_pair({
        "page_id": str(page.id),
        "type": "page",
        "session_epoch": int(page.session_epoch or 0),
    })
    system_log("page_login", result="success", page_id=str(page.id), page_username=page.page_username)
    return ok(tokens, "Login successful.")


# ==================== TOKEN REFRESH (S2.M3) ====================
# Rotates the refresh token. Old refresh jti is revoked in an in-memory
# blacklist so a leaked refresh can't outlive a legitimate rotation.
@router.post("/refresh")
@limiter.limit(LOGIN_RATE_LIMIT)
def refresh_tokens(request: Request, payload: schemas.TokenRefreshRequest):
    tokens = auth_service.rotate_tokens(payload.refresh_token)
    return ok(tokens, "Tokens refreshed.")
