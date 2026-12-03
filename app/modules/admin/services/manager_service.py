"""Manager accounts: sales staff who register Pages and ask for subscriptions.

A manager is an `admins` row with role "manager". The super admin creates, edits, disables and resets them;
a manager only edits their own name, phone and password.
"""
from __future__ import annotations

import re
import uuid

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app import models
from app.core import auth
from app.modules.admin.repositories import manager_repo
from app.modules.pages.services import page_service

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MIN_PASSWORD = 8


def _new_password() -> str:
    return auth.generate_password()


def _check_password(pw: str) -> None:
    if len(pw or "") < MIN_PASSWORD:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"The password must be at least {MIN_PASSWORD} characters.")


def serialize(a: models.Admin, pages: int | None = None) -> dict:
    out = {"id": str(a.id), "email": a.email, "full_name": a.full_name, "phone": a.phone,
           "is_active": bool(a.is_active), "created_at": a.created_at.isoformat() + "Z"}
    if pages is not None:
        out["pages"] = pages
    return out


def list_managers_page(db: Session, params, active=None) -> tuple[list[dict], int]:
    """(one page of managers with their Page counts, total managers matching)."""
    rows, total = manager_repo.list_managers_page(db, params, active)
    counts = page_service.pages_per_manager(db, [m.id for m in rows])
    return [serialize(m, counts.get(m.id, 0)) for m in rows], total


def create_manager(db: Session, email: str, full_name: str, phone: str | None, password: str | None) -> dict:
    email = (email or "").strip().lower()
    if not _EMAIL.match(email):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Enter a valid email address.")
    if not (full_name or "").strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Enter the manager's name.")
    if manager_repo.email_taken(db, email):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="This email is already used.")
    pw = (password or "").strip() or _new_password()
    _check_password(pw)
    row = models.Admin(email=email, password=auth.hash_password(pw), full_name=full_name.strip(),
                       phone=(phone or "").strip() or None, role="manager", is_active=True)
    manager_repo.add(db, row)
    db.commit()
    db.refresh(row)
    return {**serialize(row, 0), "password": pw}      # shown once; only the hash is stored


def _get(db: Session, manager_id: uuid.UUID) -> models.Admin:
    row = manager_repo.get_manager(db, manager_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Manager not found.")
    return row


def require_active_manager(db: Session, manager_id: uuid.UUID | None) -> models.Admin:
    """Every Page belongs to a manager: the admin picks an existing, active one."""
    if manager_id is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Choose the manager this Page belongs to. Create a manager first if there is none.")
    row = manager_repo.get_manager(db, manager_id)
    if row is None or not row.is_active:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Choose an active manager.")
    return row


def names(db: Session, ids) -> dict:
    """manager id -> display name, for the managers of the Pages being shown."""
    return manager_repo.names_for(db, ids)


def reassign_page(db: Session, page_id: uuid.UUID, manager_id: uuid.UUID | None) -> dict:
    """Give a Page to another manager, or back to the super admin (manager_id null)."""
    if manager_id is not None:
        _get(db, manager_id)
    page_service.set_manager(db, page_id, manager_id)
    return {"page_id": str(page_id), "manager_id": str(manager_id) if manager_id else None}


def update_manager(db: Session, manager_id: uuid.UUID, full_name: str | None, phone: str | None,
                   is_active: bool | None) -> dict:
    row = _get(db, manager_id)
    if full_name is not None:
        if not full_name.strip():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Enter the manager's name.")
        row.full_name = full_name.strip()
    if phone is not None:
        row.phone = phone.strip() or None
    if is_active is not None:
        row.is_active = bool(is_active)       # a disabled manager cannot log in; their Pages stay as they are
    db.commit()
    return serialize(row)


def delete_manager(db: Session, manager_id: uuid.UUID) -> dict:
    """Delete a manager account. Only a manager: a super admin (so never yourself) is "not found" here.
    Their Pages stay and have no manager afterwards; their own requests go with the account."""
    row = _get(db, manager_id)
    pages = manager_repo.unassign_pages(db, row.id)
    manager_repo.delete(db, row)
    db.commit()
    return {"id": str(manager_id), "deleted": True, "pages_unassigned": pages}


def reset_password(db: Session, manager_id: uuid.UUID) -> dict:
    row = _get(db, manager_id)
    pw = _new_password()
    row.password = auth.hash_password(pw)
    db.commit()
    return {"id": str(row.id), "password": pw}


def update_profile(db: Session, me: models.Admin, full_name: str | None, phone: str | None) -> dict:
    if full_name is not None:
        if not full_name.strip():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Enter your name.")
        me.full_name = full_name.strip()
    if phone is not None:
        me.phone = phone.strip() or None
    db.commit()
    return serialize(me)


def change_password(db: Session, me: models.Admin, current: str, new: str) -> None:
    if not auth.verify_password(current or "", me.password):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="The current password is not correct.")
    _check_password(new)
    me.password = auth.hash_password(new)
    db.commit()
