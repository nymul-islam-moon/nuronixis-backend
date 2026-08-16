import uuid
from datetime import datetime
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


# ── Password-reset flow (S2.M2) ───────────────────────────────────────────

def set_password_reset(
    db: Session, page: models.Page, token_hash: str, expires_at: datetime
) -> models.Page:
    """Attach a fresh reset token hash + expiry to a page."""
    page.password_reset_token_hash = token_hash
    page.password_reset_expires_at = expires_at
    db.commit()
    db.refresh(page)
    return page


def get_by_valid_reset_token(db: Session, token_hash: str) -> Optional[models.Page]:
    """Look up a page by an unexpired reset-token hash. Returns None if no
    page matches or the token has expired."""
    return (
        db.query(models.Page)
        .filter(models.Page.password_reset_token_hash == token_hash)
        .filter(models.Page.password_reset_expires_at > datetime.utcnow())
        .first()
    )


def clear_password_reset_and_set_password(
    db: Session, page: models.Page, new_password_hash: str
) -> models.Page:
    """Atomic single-use finish: update the password and burn the token in
    one commit so a leaked token can't be reused after reset."""
    page.page_password_hash = new_password_hash
    page.password_reset_token_hash = None
    page.password_reset_expires_at = None
    db.commit()
    db.refresh(page)
    return page
