"""Repository for ConversationSession — per-(psid, page) session recency,
preferred language, and last_search_results follow-up memory."""
from __future__ import annotations

from typing import Optional

from sqlalchemy import func, null, or_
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


def delete_for_psid(db: Session, psid: str, page_id) -> int:
    """Delete the customer's session row (context, cart, preferences)."""
    S = models.ConversationSession
    return (
        db.query(S)
        .filter(S.psid == psid, S.page_id == page_id)
        .delete(synchronize_session=False)
    )


def add(db: Session, session_row: models.ConversationSession) -> None:
    db.add(session_row)


def clear_message_text_idle_since(db: Session, cutoff) -> int:
    """Drop the stored conversation text (recent_turns) and the last shown
    search results from sessions idle since before `cutoff`. The row itself,
    language and cart stay. Returns rows changed; caller commits."""
    S = models.ConversationSession
    return (
        db.query(S)
        .filter(S.last_message_at < cutoff)
        .filter(or_(S.last_search_results.isnot(None),
                    func.coalesce(func.jsonb_array_length(S.recent_turns), 0) > 0))
        .update({S.recent_turns: [], S.last_search_results: null()}, synchronize_session=False)
    )
