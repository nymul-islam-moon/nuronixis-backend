"""Repository for MetaDeletionRequest (Meta data-deletion callback)."""
import uuid
from typing import Optional

from sqlalchemy.orm import Session

from app import models


def add(db: Session, req: models.MetaDeletionRequest) -> models.MetaDeletionRequest:
    db.add(req)
    db.commit()
    db.refresh(req)
    return req


def get_by_id(db: Session, request_id) -> Optional[models.MetaDeletionRequest]:
    return db.query(models.MetaDeletionRequest).filter(
        models.MetaDeletionRequest.id == uuid.UUID(str(request_id))).first()


def get_by_code(db: Session, code: str) -> Optional[models.MetaDeletionRequest]:
    return db.query(models.MetaDeletionRequest).filter(
        models.MetaDeletionRequest.confirmation_code == code).first()
