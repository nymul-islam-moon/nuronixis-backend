"""Home page content the super admin manages: frequently asked questions (English and Bangla)."""
import uuid
from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, Integer, Text
from sqlalchemy.dialects.postgresql import UUID

from app.core.database import Base


class FaqItem(Base):
    """One question and answer of the home page, in both languages, shown in `position` order."""
    __tablename__ = "site_faqs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    position = Column(Integer, nullable=False, default=0, index=True)
    question_en = Column(Text, nullable=False)
    answer_en = Column(Text, nullable=False)
    question_bn = Column(Text, nullable=False)
    answer_bn = Column(Text, nullable=False)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
