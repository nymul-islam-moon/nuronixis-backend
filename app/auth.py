import os
import uuid
from datetime import datetime, timedelta
import bcrypt
from jose import JWTError, jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session
from app.database import get_db
from app import models

SECRET_KEY = os.getenv("SECRET_KEY", "your-very-secret-random-key-minimum-32-characters-make-it-very-random-and-secure")
ALGORITHM = os.getenv("ALGORITHM", "HS256")
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", 1440))

# Two SEPARATE bearer schemes so the Swagger docs (/docs) show two independent
# "Authorize" slots — one for the admin token, one for the customer token.
# Admin and customer are different tables / accounts / tokens.
admin_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="AdminBearer",
    description="Admin JWT — get it from POST /authorize/login",
)
customer_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="CustomerBearer",
    description="Customer JWT — get it from POST /api/login",
)
# Third scheme: per-page operator login (issued by POST /page/login).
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
    payload = _payload_from_credentials(credentials, "admin")
    admin = db.query(models.Admin).filter(models.Admin.email == payload.get("email")).first()
    if not admin:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Admin not found")
    return admin


def get_current_customer(
    credentials: HTTPAuthorizationCredentials = Depends(customer_scheme),
    db: Session = Depends(get_db),
) -> models.Customer:
    payload = _payload_from_credentials(credentials, "customer")
    customer = db.query(models.Customer).filter(models.Customer.email == payload.get("email")).first()
    if not customer:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Customer not found")
    return customer


def get_current_page(
    token: HTTPAuthorizationCredentials = Depends(page_scheme),
    db: Session = Depends(get_db),
) -> models.Page:
    payload = _payload_from_credentials(token, "page")
    raw_page_id = payload.get("page_id")
    if not raw_page_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    try:
        page_uuid = uuid.UUID(str(raw_page_id))
    except (ValueError, TypeError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    page = db.query(models.Page).filter(models.Page.id == page_uuid).first()
    if not page:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Page not found")
    if not page.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Page is inactive")
    return page
