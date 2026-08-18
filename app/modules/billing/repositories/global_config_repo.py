"""Read-only accessor for the GlobalConfig singleton (S6.M6 seed).

Writes are handled by the admin CRUD; every hot-path caller only reads.
"""
from typing import Optional

from sqlalchemy.orm import Session

from app import models


def get_value(db: Session, key: str) -> Optional[str]:
    row = db.query(models.GlobalConfig).filter(models.GlobalConfig.key == key).first()
    return row.value if row else None
