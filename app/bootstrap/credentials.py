"""Encrypt Meta credentials that are still stored as plain text.

Runs on every startup; a no-op when META_CREDENTIALS_KEY is unset or every
row is already encrypted. Uses raw SQL so the stored value is seen as-is
(the ORM column type would decrypt it on read).
"""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core import secret_box
import logging

logger = logging.getLogger(__name__)

_COLUMNS = ("meta_app_secret", "meta_page_access_token")


def encrypt_plaintext_meta_credentials(db: Session) -> int:
    if secret_box._fernet() is None:
        return 0
    rows = db.execute(text(f"SELECT id, {', '.join(_COLUMNS)} FROM pages")).mappings().all()
    converted = 0
    for row in rows:
        updates = {c: secret_box.encrypt(row[c]) for c in _COLUMNS
                   if row[c] and not secret_box.is_encrypted(row[c])}
        if not updates:
            continue
        sets = ", ".join(f"{c} = :{c}" for c in updates)
        db.execute(text(f"UPDATE pages SET {sets} WHERE id = :id"), {**updates, "id": row["id"]})
        converted += 1
    db.commit()
    if converted:
        logger.info(f"[bootstrap.credentials] encrypted Meta credentials for {converted} page(s)")
    return converted
