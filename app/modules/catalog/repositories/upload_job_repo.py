"""Repository for the UploadJob model — CSV upload pipeline state."""
import uuid
from typing import Optional
from sqlalchemy.orm import Session
from app import models


def get_by_id(db: Session, job_id: uuid.UUID) -> Optional[models.UploadJob]:
    return db.query(models.UploadJob).filter(models.UploadJob.id == job_id).first()
