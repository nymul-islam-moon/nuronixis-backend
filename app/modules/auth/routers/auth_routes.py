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
from app.core.rate_limiting import limiter, LOGIN_RATE_LIMIT, REFRESH_RATE_LIMIT
from app.modules.auth.services import auth_service
from app.modules.pages.services import page_service
from app.core.api_response import ok
from app.modules.security.services import security_service as guard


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
    guard.before_login(db, request, "admin", credentials.email, credentials.turnstile_token)
    try:
        admin = auth_service.admin_login(db, credentials.email, credentials.password)
    except HTTPException:
        guard.login_failed(db, request, "admin", credentials.email)
        raise
    guard.login_succeeded(request, "admin", credentials.email)
    tokens = _issue_token_pair({"email": admin.email, "type": "admin"})
    return ok(tokens, "Login successful.")


# ==================== PAGE OWNER LOGIN ====================
@router.post("/page/login")
@limiter.limit(LOGIN_RATE_LIMIT)
def page_login(request: Request, credentials: schemas.PageLogin, db: Session = Depends(get_db)):
    guard.before_login(db, request, "page", credentials.page_username, credentials.turnstile_token)
    page = page_service.get_page_by_username(db, credentials.page_username)
    if not page or not auth.verify_password(credentials.page_password, page.page_password_hash):
        guard.login_failed(db, request, "page", credentials.page_username)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid username or password.")
    guard.login_succeeded(request, "page", credentials.page_username)
    cache.clear_page_cache(str(page.id))
    tokens = _issue_token_pair({
        "page_id": str(page.id),
        "type": "page",
        "session_epoch": int(page.session_epoch or 0),
    })
    return ok(tokens, "Login successful.")


# ==================== TOKEN REFRESH (S2.M3) ====================
# Rotates the refresh token. The old refresh jti is revoked in Redis (shared
# by every API process) so a leaked refresh can't outlive a legitimate
# rotation, and two requests racing with the same token can't both rotate it.
@router.post("/refresh")
@limiter.limit(REFRESH_RATE_LIMIT)
def refresh_tokens(request: Request, payload: schemas.TokenRefreshRequest):
    tokens = auth_service.rotate_tokens(payload.refresh_token)
    return ok(tokens, "Tokens refreshed.")


# ==================== LOGOUT (N7) ====================
# Revokes the caller's refresh token so it can't mint new access tokens after
# the user signs out. Always answers 200 — logout must never fail visibly, and
# an invalid or already-revoked token is already as logged out as it gets.
@router.post("/logout")
@limiter.limit(REFRESH_RATE_LIMIT)
def logout(request: Request, payload: schemas.TokenRefreshRequest):
    auth_service.revoke_refresh_token(payload.refresh_token)
    return ok(None, "Logged out.")

