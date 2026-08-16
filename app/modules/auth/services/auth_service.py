"""Auth service — login + password reset for both admins and page owners."""
import hashlib
import secrets
from datetime import datetime, timedelta
from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.core import auth
from app.modules.admin.services import admin_service
from app.modules.pages.services import page_service
from app.shared.system_log import system_log


# ── Admin login (unchanged) ───────────────────────────────────────────────

def admin_login(db: Session, email: str, password: str):
    admin = admin_service.get_admin_by_email(db, email)
    if not admin or not auth.verify_password(password, admin.password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )
    return admin


# ── Page-owner password reset (S2.M2) ─────────────────────────────────────

PASSWORD_RESET_TTL = timedelta(hours=1)
RESET_TOKEN_BYTES = 32  # 256-bit


def _hash_token(token: str) -> str:
    """We store only SHA-256(token). A DB dump doesn't leak usable tokens."""
    return hashlib.sha256(token.encode()).hexdigest()


def request_page_password_reset(db: Session, page_username: str) -> dict:
    """Issue a one-hour reset token for the given page_username. Response
    payload is INTENTIONALLY the same whether the username exists or not
    (no user enumeration). If the user exists, we log the reset URL to
    system_log so ops can deliver it out-of-band until SMTP is wired
    (S2.M2 follow-up)."""
    generic_ok = {
        "status": "ok",
        "message": "If that account exists, a reset link has been generated.",
    }
    page = page_service.get_page_by_username(db, page_username)
    if not page:
        # Constant-time-ish: still log a failed attempt so brute-forcers show
        # up in the same audit stream, and return the same message.
        system_log("page_password_reset_requested", result="no_match",
                   page_username=page_username)
        return generic_ok

    token = secrets.token_urlsafe(RESET_TOKEN_BYTES)
    token_hash = _hash_token(token)
    expires_at = datetime.utcnow() + PASSWORD_RESET_TTL
    page_service.set_password_reset(db, page, token_hash, expires_at)

    # DEV DELIVERY: log the reset URL so the admin can hand it to the page
    # owner manually. Production must wire an SMTP hook here — see S2.M2
    # follow-up note in the ledger.
    system_log(
        "page_password_reset_requested",
        result="issued",
        page_id=str(page.id),
        page_username=page.page_username,
        reset_url=f"/page/reset-password?token={token}",
        expires_at=expires_at.isoformat() + "Z",
    )
    return generic_ok


def rotate_tokens(refresh_token: str) -> dict:
    """S2.M3 — verify a refresh token, revoke its jti, mint a new access +
    refresh pair. Returns {access_token, refresh_token, token_type}."""
    from datetime import datetime  # local to avoid module-top clash with the file's other datetime uses
    payload = auth.verify_refresh_token(refresh_token)
    # Revoke the old refresh token so it can't be reused.
    old_jti = payload.get("jti")
    old_exp = datetime.utcfromtimestamp(payload.get("exp"))
    auth.revoke_refresh_jti(old_jti, old_exp)

    # Rebuild the identity claims — carry over the caller's own claims minus
    # anything that's per-token (exp/jti/token_use).
    identity = {k: v for k, v in payload.items() if k not in ("exp", "jti", "token_use")}
    new_access = auth.create_access_token(identity)
    new_refresh, _, _ = auth.create_refresh_token(identity)
    system_log("token_refresh", result="ok", identity=identity.get("email") or identity.get("page_id"))
    return {"access_token": new_access, "refresh_token": new_refresh, "token_type": "bearer"}


def confirm_page_password_reset(db: Session, token: str, new_password: str) -> dict:
    """Verify the reset token, hash the new password, and burn the token
    atomically. Rejects expired / unknown / already-used tokens with 400."""
    if not token or not new_password:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Token and new password are required.")
    if len(new_password) < 8:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Password must be at least 8 characters.")

    page = page_service.get_page_by_valid_reset_token(db, _hash_token(token))
    if not page:
        system_log("page_password_reset_confirmed", result="invalid_or_expired")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Reset link is invalid or has expired.")

    new_hash = auth.hash_password(new_password)
    page_service.clear_reset_and_set_password(db, page, new_hash)
    system_log("page_password_reset_confirmed", result="success",
               page_id=str(page.id), page_username=page.page_username)
    return {"status": "ok", "message": "Password updated. You can now log in."}
