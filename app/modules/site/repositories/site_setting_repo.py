"""Key/value access for public website settings (branding).

Stored in the shared `global_config` table under `site.*` keys so no new
table is needed.
"""
from typing import Optional

from sqlalchemy.orm import Session

from app import models


def get_value(db: Session, key: str) -> Optional[str]:
    row = db.query(models.GlobalConfig).filter(models.GlobalConfig.key == key).first()
    return row.value if row else None


def set_value(db: Session, key: str, value: str, description: Optional[str] = None) -> None:
    row = db.query(models.GlobalConfig).filter(models.GlobalConfig.key == key).first()
    if row is None:
        db.add(models.GlobalConfig(key=key, value=value, description=description))
    else:
        row.value = value
    db.commit()


def delete_value(db: Session, key: str) -> None:
    db.query(models.GlobalConfig).filter(models.GlobalConfig.key == key).delete()
    db.commit()
