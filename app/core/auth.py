import os
import uuid
from datetime import datetime, timedelta
import bcrypt
from jose import JWTError, jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session
from app.core.database import get_db
from app import models

SECRET_KEY = os.getenv("SECRET_KEY", "your-very-secret-random-key-minimum-32-characters-make-it-very-random-and-secure")
ALGORITHM = os.getenv("ALGORITHM", "HS256")
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", 1440))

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
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt


def verify_token(token: str) -> dict:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return payload
    except JWTError:
        return None


def _payload_from_credentials(credentials: HTTPAuthorizationCredentials, expected_type: str) -> dict:
    if credentials is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")

    payload = verify_token(credentials.credentials)
    if not payload:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

    if payload.get("type") != expected_type:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authorized")

    return payload


def get_current_admin(
    credentials: HTTPAuthorizationCredentials = Depends(admin_scheme),
    db: Session = Depends(get_db),
) -> models.Admin:
    # Lazy import to avoid a boot-time cycle between core.auth and the modules
    # that themselves import core.auth for their route dependencies.
    from app.modules.admin.services import admin_service
    payload = _payload_from_credentials(credentials, "admin")
    admin = admin_service.get_admin_by_email(db, payload.get("email"))
    if not admin:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Admin not found")
    return admin


def get_current_page(
    token: HTTPAuthorizationCredentials = Depends(page_scheme),
    db: Session = Depends(get_db),
) -> models.Page:
    from app.modules.pages.services import page_service
    payload = _payload_from_credentials(token, "page")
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
    return page
