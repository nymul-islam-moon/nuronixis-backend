"""LLM activation service — simple on/off check per page."""
import uuid
from sqlalchemy.orm import Session
from app import models


def is_llm_active(db: Session, page_id: uuid.UUID) -> bool:
    """Check if LLM is enabled for this page.

    Returns True if page.llm_enabled is True.
    Later, when subscription system is added, will also check subscription status.
    """
    page = db.query(models.Page).filter(models.Page.id == page_id).first()
    if not page:
        return False
    return page.llm_enabled
