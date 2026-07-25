import os
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from app import auth, models
from app.repositories import admin_repo


def admin_login(db: Session, email: str, password: str) -> models.Admin:
    admin = admin_repo.get_by_email(db, email)
    if not admin or not auth.verify_password(password, admin.password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )
    return admin


def sync_admin_from_env(db: Session) -> None:
    """Idempotent: sync admin from .env — updates if exists, creates if not.
    Single-operator system: there is only one admin, seeded from .env."""
    email = os.getenv("ADMIN_EMAIL", "admin@example.com")
    password = os.getenv("ADMIN_PASSWORD", "defaultpassword")
    full_name = os.getenv("ADMIN_NAME")
    admin = admin_repo.get_by_email(db, email)
    if admin:
        admin.password = auth.hash_password(password)
        if full_name:
            admin.full_name = full_name
    else:
        admin = models.Admin(
            email=email,
            password=auth.hash_password(password),
            full_name=full_name,
        )
        db.add(admin)
    db.commit()
    print(f"[ADMIN SYNC] Admin synced from .env — email={email} name={full_name!r}", flush=True)
