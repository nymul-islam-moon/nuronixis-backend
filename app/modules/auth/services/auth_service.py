from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app.core import auth
from app.modules.admin.services import admin_service


def admin_login(db: Session, email: str, password: str):
    admin = admin_service.get_admin_by_email(db, email)
    if not admin or not auth.verify_password(password, admin.password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )
    return admin
