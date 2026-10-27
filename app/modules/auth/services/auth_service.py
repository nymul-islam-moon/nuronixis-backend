"""Auth service — login + JWT refresh. Page password reset lives in
page_service (admin-triggered, S2.M2 pivot)."""
from datetime import datetime
from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.core import auth
from app.modules.admin.services import admin_service


def admin_login(db: Session, email: str, password: str):
    admin = admin_service.get_admin_by_email(db, email)
    if not admin or not admin.is_active or not auth.verify_password(password, admin.password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )
    return admin


def rotate_tokens(refresh_token: str) -> dict:
    """S2.M3 — verify a refresh token, revoke its jti, mint a new access +
    refresh pair. Returns {access_token, refresh_token, token_type}."""
    payload = auth.verify_refresh_token(refresh_token)
    # Revoke the old refresh token so it can't be reused.
    old_jti = payload.get("jti")
    old_exp = datetime.utcfromtimestamp(payload.get("exp"))
    if not auth.revoke_refresh_jti(old_jti, old_exp):
        # Another request already rotated this exact token.
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Refresh token has been revoked")

    # Rebuild the identity claims — carry over the caller's own claims minus
    # anything that's per-token (exp/jti/token_use). session_epoch is
    # preserved so the S2.M2 admin-reset invalidation still fires — a
    # token minted from a refresh with a stale epoch will be rejected by
    # get_current_page on first use.
    identity = {k: v for k, v in payload.items() if k not in ("exp", "jti", "token_use")}
    new_access = auth.create_access_token(identity)
    new_refresh, _, _ = auth.create_refresh_token(identity)
    return {"access_token": new_access, "refresh_token": new_refresh, "token_type": "bearer"}


def revoke_refresh_token(refresh_token: str) -> None:
    """N7 — best-effort revoke on logout. Silently ignores anything that
    isn't a valid refresh token."""
    payload = auth.verify_token(refresh_token) if refresh_token else None
    if not payload or payload.get("token_use") != "refresh" or not payload.get("jti"):
        return
    auth.revoke_refresh_jti(payload["jti"], datetime.utcfromtimestamp(payload.get("exp")))

