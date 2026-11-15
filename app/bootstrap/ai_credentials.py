"""One-time move of the old OPEN_AI_API_KEY (.env) into the AI API table.

After the key is in the table the code never reads the environment variable again. Runs on every startup and
does nothing once the table has a row. The environment variable is read here only, for this one move.
"""
from __future__ import annotations

import logging
import os

from sqlalchemy.orm import Session

from app.core import secret_box
from app.modules.admin.services import ai_credential_service

logger = logging.getLogger(__name__)


def import_env_openai_key(db: Session) -> bool:
    key = (os.getenv("OPEN_AI_API_KEY") or "").strip()
    if not key:
        return False
    if not secret_box.encryption_available():
        logger.error("[bootstrap.ai] OPEN_AI_API_KEY found but META_CREDENTIALS_KEY is not set, so it was NOT "
                     "imported. Set META_CREDENTIALS_KEY, restart, or add the key in the AI API section.")
        return False
    imported = ai_credential_service.import_legacy_key(db, key)
    if imported:
        logger.info("[bootstrap.ai] imported the OpenAI key from the environment into the AI API table")
    return imported
