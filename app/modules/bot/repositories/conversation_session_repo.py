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


MAX_TURNS = 6
_USER_TURN_CHARS = 400
_BOT_TURN_CHARS = 200


def append_turns(db: Session, session_row: models.ConversationSession, turns: list[tuple[str, str]]) -> None:
    """Add (role, text) turns — role is "user" or "bot" — keeping the last
    MAX_TURNS of both sides. Same 7-day retention as the rest of recent_turns."""
    kept = list(session_row.recent_turns or [])
    for role, text in turns:
        limit = _USER_TURN_CHARS if role == "user" else _BOT_TURN_CHARS
        kept.append({"role": role, "text": (text or "")[:limit]})
    session_row.recent_turns = kept[-MAX_TURNS:]
    db.commit()


def clear_context(db: Session, session_row: models.ConversationSession) -> None:
    """Forget the products shown and the recent messages, so the next message
    is not read as a follow-up to them (used once an order is placed)."""
    session_row.recent_turns = []
    session_row.last_search_results = None
    db.commit()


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


def delete_for_psid(db: Session, page_id, psid: str) -> int:
    """Delete one customer's session row on a page. Caller commits."""
    return (
        db.query(models.ConversationSession)
        .filter(models.ConversationSession.page_id == page_id,
                models.ConversationSession.psid == psid)
        .delete(synchronize_session=False)
    )


def list_by_psid_like(db: Session, psid_like: str, last_message_before=None) -> list[models.ConversationSession]:
    """Sessions whose psid matches a LIKE pattern, optionally only those idle
    since before `last_message_before`. Used to find Bot Tester sessions."""
    q = db.query(models.ConversationSession).filter(models.ConversationSession.psid.like(psid_like))
    if last_message_before is not None:
        q = q.filter(models.ConversationSession.last_message_at < last_message_before)
    return q.all()
