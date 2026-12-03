import os
import secrets
import string
import uuid
import logging
from datetime import datetime, timedelta
import bcrypt
from jose import JWTError, jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session
from app.core.database import get_db
from app import models

logger = logging.getLogger(__name__)

SECRET_KEY = os.getenv("SECRET_KEY", "your-very-secret-random-key-minimum-32-characters-make-it-very-random-and-secure")
ALGORITHM = os.getenv("ALGORITHM", "HS256")
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", 1440))
REFRESH_TOKEN_EXPIRE_DAYS = int(os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", 7))

# Revoked refresh-token jtis live in Redis (app.integrations.token_revocation)
# so every API process and restart sees the same set. This dict is only the
# fallback while Redis is unreachable. Values are the jti's original expiry
# timestamp; entries past that are dropped so the dict can't grow unbounded.
_REVOKED_REFRESH_JTIS: dict[str, datetime] = {}


def _sweep_revoked_jtis() -> None:
    """Cheap opportunistic cleanup — drop entries whose refresh token would
    have expired anyway. O(n) but n stays small in practice."""
    now = datetime.utcnow()
    for jti in [k for k, exp in _REVOKED_REFRESH_JTIS.items() if exp < now]:
        _REVOKED_REFRESH_JTIS.pop(jti, None)


def revoke_refresh_jti(jti: str, expires_at: datetime) -> bool:
    """Revoke a refresh token id. Returns False if it was already revoked,
    so a caller rotating tokens can refuse the second of two racing
    requests instead of minting two token families."""
    from app.integrations import token_revocation
    try:
        return token_revocation.claim(jti, expires_at)
    except Exception as exc:  # noqa: BLE001 — Redis down: fall back to process memory
        logger.warning(f"Refresh revocation store unavailable, using memory: {exc}")
        _sweep_revoked_jtis()
        if jti in _REVOKED_REFRESH_JTIS:
            return False
        _REVOKED_REFRESH_JTIS[jti] = expires_at
        return True


def is_refresh_jti_revoked(jti: str) -> bool:
    from app.integrations import token_revocation
    _sweep_revoked_jtis()
    if jti in _REVOKED_REFRESH_JTIS:
        return True
    try:
        return token_revocation.is_revoked(jti)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Refresh revocation store unavailable: {exc}")
        return False

# Two SEPARATE bearer schemes so the Swagger docs (/docs) show two independent
# "Authorize" slots — one for the admin token, one for the page token.
admin_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="AdminBearer",
    description="Admin JWT — get it from POST /authorize/login",
)
# Page operator login (issued by POST /page/login).
page_scheme = HTTPBearer(
    bearerFormat="JWT",
    scheme_name="PageBearer",
    auto_error=True,
    description="Page JWT — get it from POST /page/login",
)


def hash_password(password: str) -> str:
    # bcrypt only uses the first 72 bytes of the password
    pw = password.encode("utf-8")[:72]
    return bcrypt.hashpw(pw, bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, hashed: str) -> bool:
    pw = password.encode("utf-8")[:72]
    try:
        return bcrypt.checkpw(pw, hashed.encode("utf-8"))
    except (ValueError, TypeError):
        return False


def create_access_token(data: dict) -> str:
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire, "token_use": "access"})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt


def create_refresh_token(data: dict) -> tuple[str, str, datetime]:
    """Longer-lived companion token used only against POST /api/auth/refresh
    to mint a fresh access + refresh pair. Returns (token, jti, expires_at)
    so the caller can persist / revoke by jti later."""
    to_encode = data.copy()
    jti = uuid.uuid4().hex
    expire = datetime.utcnow() + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)
    to_encode.update({"exp": expire, "token_use": "refresh", "jti": jti})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt, jti, expire


def verify_token(token: str) -> dict:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return payload
    except JWTError as e:
        logger.error(f"JWT decode failed: {str(e)}, token_prefix: {token[:20] if token else 'None'}, secret_len: {len(SECRET_KEY)}, algorithm: {ALGORITHM}")
        return None


def verify_refresh_token(token: str) -> dict:
    """Decode + validate a refresh token. Rejects anything that isn't a
    refresh token or whose jti has been revoked. Raises 401 on any failure
    with a message safe to expose to clients."""
    payload = verify_token(token)
    if not payload:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")
    if payload.get("token_use") != "refresh":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not a refresh token")
    jti = payload.get("jti")
    if not jti or is_refresh_jti_revoked(jti):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token has been revoked")
    return payload


def _access_payload(token: str | None, expected_type: str) -> dict:
    """Decode an ACCESS token of the expected type or raise 401. Refresh
    tokens carry the same identity claims, so token_use must be checked here
    or a 7-day refresh token would work as a bearer token everywhere."""
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")

    payload = verify_token(token)
    if not payload:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

    if payload.get("token_use") != "access":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not an access token")

    if payload.get("type") != expected_type:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authorized")

    return payload


def _payload_from_credentials(credentials: HTTPAuthorizationCredentials, expected_type: str) -> dict:
    if credentials is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return _access_payload(credentials.credentials, expected_type)


def _admin_from_payload(db: Session, payload: dict) -> models.Admin:
    # Lazy import to avoid a boot-time cycle between core.auth and the modules
    # that themselves import core.auth for their route dependencies.
    from app.modules.admin.services import admin_service
    admin = admin_service.get_admin_by_email(db, payload.get("email"))
    if not admin or not admin.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Admin not found")
    return admin


def _super_admin_from_payload(db: Session, payload: dict) -> models.Admin:
    """Every /api/admin/* route: a manager account is refused (403) however it got a valid token."""
    admin = _admin_from_payload(db, payload)
    if admin.role != "super_admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed for this account.")
    return admin


def _page_from_payload(db: Session, payload: dict) -> models.Page:
    from app.modules.pages.services import page_service
    raw_page_id = payload.get("page_id")
    if not raw_page_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    try:
        page_uuid = uuid.UUID(str(raw_page_id))
    except (ValueError, TypeError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    page = page_service.get_page(db, page_uuid)
    if not page:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Page not found")
    # S2.M2 (pivoted) — reject tokens issued before the last admin-triggered
    # password reset (or any other epoch bump).
    token_epoch = payload.get("session_epoch")
    if token_epoch is None or int(token_epoch) != int(page.session_epoch or 0):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Session invalidated. Please log in again.")
    return page


def admin_from_query_token(db: Session, token: str | None) -> models.Admin:
    """Same checks as get_current_admin, for routes that take the token as a
    query parameter (EventSource cannot send headers)."""
    return _super_admin_from_payload(db, _access_payload(token, "admin"))


def page_from_query_token(db: Session, token: str | None) -> models.Page:
    """Same checks as get_current_page (incl. session_epoch), for routes that
    take the token as a query parameter."""
    return _page_from_payload(db, _access_payload(token, "page"))


def _qa_token(request: Request, credentials, db: Session):
    """The QA access token (nxops_…) in this request, or None for a normal login. Lazy import: the ops
    module imports this one."""
    from app.modules.ops.services import qa_access
    raw = credentials.credentials if credentials is not None else None
    if not qa_access.is_qa_credential(raw):
        return None
    return qa_access.authenticate(db, request, raw)


# No look-alike characters (0/O, 1/l/I), so a password read aloud or copied by hand is not mistyped.
_PASSWORD_ALPHABET = "".join(c for c in string.ascii_letters + string.digits if c not in "0O1lI")


def generate_password(length: int = 12) -> str:
    """The one generator for every password the system makes (Page register/reset, manager create/reset)."""
    return "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(length))


def get_current_admin(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(admin_scheme),
    db: Session = Depends(get_db),
) -> models.Admin:
    token = _qa_token(request, credentials, db)
    if token is not None:
        from app.modules.ops.services import qa_access
        return qa_access.first_admin(db)
    return _super_admin_from_payload(db, _payload_from_credentials(credentials, "admin"))


def get_current_manager(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(admin_scheme),
    db: Session = Depends(get_db),
) -> models.Admin:
    """/api/manager/*: only an active manager account. The super admin has the whole admin panel instead.

    A QA access token may READ the manager panel as the manager who owns its bound Page (writes are refused
    by qa_access.authenticate), so the manager screens can be checked without sharing a manager's password."""
    qa = _qa_token(request, credentials, db)
    if qa is not None:
        from app.modules.ops.services import qa_access
        from app.modules.admin.services import admin_service
        page = qa_access.bound_page(db, qa)
        manager = admin_service.get_admin_by_id(db, page.manager_id) if page.manager_id else None
        if manager is None or manager.role != "manager" or not manager.is_active:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This Page has no active manager.")
        return manager
    admin = _admin_from_payload(db, _payload_from_credentials(credentials, "admin"))
    if admin.role != "manager":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed for this account.")
    return admin


def get_current_page(
    request: Request,
    token: HTTPAuthorizationCredentials = Depends(page_scheme),
    db: Session = Depends(get_db),
) -> models.Page:
    qa = _qa_token(request, token, db)
    if qa is not None:
        from app.modules.ops.services import qa_access
        return qa_access.bound_page(db, qa)
    return _page_from_payload(db, _payload_from_credentials(token, "page"))
