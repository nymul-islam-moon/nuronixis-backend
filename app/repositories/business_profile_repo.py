import uuid
from typing import Optional
from sqlalchemy.orm import Session
from app import models


def get_by_page_id(db: Session, page_id: uuid.UUID) -> Optional[models.BusinessProfile]:
    return db.query(models.BusinessProfile).filter(
        models.BusinessProfile.page_id == page_id
    ).first()


def delete_by_page_id(db: Session, page_id: uuid.UUID) -> int:
    n = db.query(models.BusinessProfile).filter(
        models.BusinessProfile.page_id == page_id
    ).delete(synchronize_session=False)
    return n
