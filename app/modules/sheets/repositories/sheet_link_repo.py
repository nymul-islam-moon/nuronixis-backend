"""google_sheet_links rows."""
from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy.orm import Session

from app import models

L = models.GoogleSheetLink


def for_page(db: Session, page_id: uuid.UUID) -> Optional[L]:
    return db.query(L).filter(L.page_id == page_id).first()


def for_pages(db: Session, page_ids: list[uuid.UUID]) -> dict:
    if not page_ids:
        return {}
    return {row.page_id: row for row in db.query(L).filter(L.page_id.in_(page_ids)).all()}


def admin(db: Session) -> Optional[L]:
    return db.query(L).filter(L.is_admin.is_(True)).first()


def add(db: Session, row: L) -> None:
    db.add(row)


def delete(db: Session, row: L) -> None:
    db.delete(row)
