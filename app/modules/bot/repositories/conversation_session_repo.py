"""Repository for ConversationSession — per-(psid, page) session recency,
preferred language, and last_search_results follow-up memory."""
from __future__ import annotations

from typing import Optional

from sqlalchemy.orm import Session

from app import models


def get_for_psid(
    db: Session, psid: str, page_id
) -> Optional[models.ConversationSession]:
    return (
        db.query(models.ConversationSession)
        .filter(
            models.ConversationSession.psid == psid,
            models.ConversationSession.page_id == page_id,
        )
        .first()
    )


def add(db: Session, session_row: models.ConversationSession) -> None:
    db.add(session_row)


def delete_for_psid(db: Session, psid: str, page_id) -> int:
    """Delete the customer's session row (context, cart, preferences)."""
    S = models.ConversationSession
    return (
        db.query(S)
        .filter(S.psid == psid, S.page_id == page_id)
        .delete(synchronize_session=False)
    )
