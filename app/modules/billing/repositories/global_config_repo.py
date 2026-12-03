"""GlobalConfig accessor (S6.M6 seed).

Hot-path callers only read; the admin settings UI writes through set_value.
"""
from typing import Optional

from sqlalchemy.orm import Session

from app import models


def get_value(db: Session, key: str) -> Optional[str]:
    row = db.query(models.GlobalConfig).filter(models.GlobalConfig.key == key).first()
    return row.value if row else None


def set_value(db: Session, key: str, value: str,
              description: Optional[str] = None) -> "models.GlobalConfig":
    """Upsert one config key. Commits."""
    row = db.query(models.GlobalConfig).filter(models.GlobalConfig.key == key).first()
    if row is None:
        row = models.GlobalConfig(key=key, value=value, description=description)
        db.add(row)
    else:
        row.value = value
        if description is not None:
            row.description = description
    db.commit()
    db.refresh(row)
    return row
