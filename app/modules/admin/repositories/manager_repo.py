"""Repository for manager accounts (admins with role "manager") and their requests."""
from __future__ import annotations

import uuid
from typing import List, Optional

from sqlalchemy.orm import Session

from app import models
from app.core.list_query import ListParams, paginate, search, sorted_by

A = models.Admin
R = models.ManagerRequest


def list_managers(db: Session) -> List[A]:
    return db.query(A).filter(A.role == "manager").order_by(A.created_at.desc()).all()


MANAGER_SORTS = {"created_at": A.created_at, "full_name": A.full_name, "email": A.email, "is_active": A.is_active}
REQUEST_SORTS = {"created_at": R.created_at, "status": R.status, "kind": R.kind}


def list_managers_page(db: Session, params: ListParams, active: Optional[bool] = None):
    """(one page of managers, total): search name, email, phone; sort created_at, full_name, email, is_active."""
    q = db.query(A).filter(A.role == "manager")
    if active is not None:
        q = q.filter(A.is_active.is_(active))
    q = search(q, params.q, A.full_name, A.email, A.phone)
    q = sorted_by(q, params, MANAGER_SORTS, default="created_at", tiebreak=A.id)
    return paginate(q, params)


def names_for(db: Session, ids) -> dict:
    """{manager id: display name} for just these managers."""
    ids = [i for i in set(ids) if i]
    if not ids:
        return {}
    return {a.id: (a.full_name or a.email) for a in db.query(A).filter(A.id.in_(ids)).all()}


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


def list_requests_page(db: Session, params: ListParams, manager_id: Optional[uuid.UUID] = None,
                       status: Optional[str] = None, page_id: Optional[uuid.UUID] = None):
    """(one page of (request, page name, page username, manager name, manager email), total), newest first.
    Search matches the Page and the manager; sort created_at, status, kind."""
    from app.core.list_query import _contains_pattern  # noqa: PLC0415
    from sqlalchemy import func, or_  # noqa: PLC0415
    q = (db.query(R, models.Page.page_name, models.Page.page_username, A.full_name, A.email)
         .join(models.Page, models.Page.id == R.page_id)
         .join(A, A.id == R.manager_id))
    if manager_id is not None:
        q = q.filter(R.manager_id == manager_id)
    if status and status != "all":
        q = q.filter(R.status == status)
    if page_id is not None:
        q = q.filter(R.page_id == page_id)
    if params.q:
        pat = _contains_pattern(params.q)
        q = q.filter(or_(*[func.lower(func.coalesce(c, "")).like(pat, escape="\\")
                           for c in (models.Page.page_name, models.Page.page_username, A.full_name, A.email, R.kind)]))
    q = sorted_by(q, params, REQUEST_SORTS, default="created_at", tiebreak=R.id)
    return paginate(q, params)


def pending_request_count(db: Session, manager_id: Optional[uuid.UUID] = None) -> int:
    q = db.query(R).filter(R.status == "pending")
    if manager_id is not None:
        q = q.filter(R.manager_id == manager_id)
    return q.count()


def pending_exists(db: Session, page_id: uuid.UUID, kind: str) -> bool:
    return db.query(R).filter(R.page_id == page_id, R.kind == kind, R.status == "pending").first() is not None


def payment_ref_used(db: Session, ref: str) -> bool:
    """A transaction id can back one request only (pending or approved)."""
    from sqlalchemy import func
    return (db.query(R).filter(R.status.in_(("pending", "approved")), func.lower(R.data["payment_ref"].astext) == ref.lower())
            .first() is not None)
