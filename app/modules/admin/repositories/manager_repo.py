"""Repository for manager accounts (admins with role "manager") and their requests."""
from __future__ import annotations

import uuid
from typing import List, Optional

from sqlalchemy.orm import Session

from app import models

A = models.Admin
R = models.ManagerRequest


def list_managers(db: Session) -> List[A]:
    return db.query(A).filter(A.role == "manager").order_by(A.created_at.desc()).all()


def get_manager(db: Session, manager_id: uuid.UUID) -> Optional[A]:
    return db.query(A).filter(A.id == manager_id, A.role == "manager").first()


def unassign_pages(db: Session, manager_id: uuid.UUID) -> int:
    """Pages of this manager go back to having no manager. Returns how many."""
    return db.query(models.Page).filter(models.Page.manager_id == manager_id).update(
        {models.Page.manager_id: None}, synchronize_session=False)


def delete(db: Session, row: A) -> None:
    db.delete(row)


def email_taken(db: Session, email: str) -> bool:
    return db.query(A).filter(A.email == email).first() is not None


def add(db: Session, row) -> None:
    db.add(row)


def get_request(db: Session, request_id: uuid.UUID) -> Optional[R]:
    return db.query(R).filter(R.id == request_id).first()


def delete_request(db: Session, row: R) -> None:
    db.delete(row)


def list_requests(db: Session, manager_id: Optional[uuid.UUID] = None, status: Optional[str] = None) -> list[tuple]:
    q = (db.query(R, models.Page.page_name, models.Page.page_username, A.full_name, A.email)
         .join(models.Page, models.Page.id == R.page_id)
         .join(A, A.id == R.manager_id))
    if manager_id is not None:
        q = q.filter(R.manager_id == manager_id)
    if status:
        q = q.filter(R.status == status)
    return q.order_by(R.created_at.desc()).limit(500).all()


def pending_exists(db: Session, page_id: uuid.UUID, kind: str) -> bool:
    return db.query(R).filter(R.page_id == page_id, R.kind == kind, R.status == "pending").first() is not None


def payment_ref_used(db: Session, ref: str) -> bool:
    """A transaction id can back one request only (pending or approved)."""
    from sqlalchemy import func
    return (db.query(R).filter(R.status.in_(("pending", "approved")), func.lower(R.data["payment_ref"].astext) == ref.lower())
            .first() is not None)
