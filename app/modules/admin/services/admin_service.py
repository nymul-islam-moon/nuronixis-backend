"""Admin service — cross-module read helpers so other modules never import
from modules.admin.repositories directly (module-boundary rule 2)."""
from typing import Optional
from sqlalchemy.orm import Session
from app import models
from app.modules.admin.repositories import admin_repo


def get_admin_by_id(db: Session, admin_id) -> Optional[models.Admin]:
    return admin_repo.get_by_id(db, admin_id)


def get_admin_by_email(db: Session, email: str) -> Optional[models.Admin]:
    return admin_repo.get_by_email(db, email)
