"""LLM activation service — simple on/off check per page."""
import uuid
from sqlalchemy.orm import Session
from app.modules.pages.repositories import page_repo


def is_llm_active(db: Session, page_id: uuid.UUID) -> bool:
    """Check if LLM is enabled for this page.

    Returns True if page.llm_enabled is True.
    """
    return page_repo.get_llm_enabled(db, page_id)
