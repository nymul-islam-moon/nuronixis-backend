import uuid
from typing import List, Optional
from sqlalchemy.orm import Session
from app import models


def get_by_id(db: Session, page_id: uuid.UUID) -> Optional[models.Page]:
    return db.query(models.Page).filter(models.Page.id == page_id).first()


def list_all(db: Session) -> List[models.Page]:
    return db.query(models.Page).order_by(models.Page.created_at.desc()).all()


def create(db: Session, page: models.Page) -> models.Page:
    db.add(page)
    db.commit()
    db.refresh(page)
    return page


def get_by_username(db: Session, page_username: str) -> Optional[models.Page]:
    return db.query(models.Page).filter(models.Page.page_username == page_username).first()


def get_by_meta_page_id(db: Session, meta_page_id: str) -> Optional[models.Page]:
    return db.query(models.Page).filter(models.Page.meta_page_id == meta_page_id).first()


def set_llm_enabled(db: Session, page: models.Page, enabled: bool) -> models.Page:
    page.llm_enabled = enabled
    db.commit()
    db.refresh(page)
    return page


def update_meta(db: Session, page: models.Page, changes: dict) -> models.Page:
    for k, v in changes.items():
        setattr(page, k, v)
    db.commit()
    db.refresh(page)
    return page


def get_llm_enabled(db: Session, page_id: uuid.UUID) -> bool:
    """Return True iff the page exists and has llm_enabled set."""
    page = db.query(models.Page).filter(models.Page.id == page_id).first()
    if not page:
        return False
    return bool(page.llm_enabled)


# ── Admin-triggered password reset (S2.M2 pivoted) ────────────────────────

def reset_password_and_bump_epoch(
    db: Session, page: models.Page, new_password_hash: str
) -> models.Page:
    """Set the new password hash AND increment session_epoch in one commit.
    Bumping the epoch invalidates every access/refresh token previously
    issued for this page (see core.auth.get_current_page)."""
    page.page_password_hash = new_password_hash
    page.session_epoch = (page.session_epoch or 0) + 1
    db.commit()
    db.refresh(page)
    return page
