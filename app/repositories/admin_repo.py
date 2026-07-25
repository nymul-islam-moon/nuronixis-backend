import uuid
from typing import Optional
from sqlalchemy.orm import Session
from app import models


def get_by_email(db: Session, email: str) -> Optional[models.Admin]:
    return db.query(models.Admin).filter(models.Admin.email == email).first()


def get_by_id(db: Session, admin_id: uuid.UUID) -> Optional[models.Admin]:
    return db.query(models.Admin).filter(models.Admin.id == admin_id).first()
