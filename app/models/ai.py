"""AI API keys the super admin manages from the panel (replaces the key in .env)."""
import uuid
from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, Index, String, Text, text
from sqlalchemy.dialects.postgresql import UUID

from app.core.database import Base
from app.core.secret_box import EncryptedText


class AiCredential(Base):
    """One OpenAI key. At most one row is active; the active key serves the bot, search and enrichment."""
    __tablename__ = "ai_credentials"
    __table_args__ = (
        Index("uq_ai_credentials_one_active", "is_active", unique=True, postgresql_where=text("is_active")),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    provider = Column(String(16), nullable=False, default="openai")
    label = Column(String(80), nullable=False)
    api_key = Column(EncryptedText, nullable=False)
    key_hint = Column(String(8), nullable=False)               # last 4 characters, the only part ever shown
    is_active = Column(Boolean, nullable=False, default=False)
    status = Column(String(16), nullable=False, default="unknown")
    status_detail = Column(Text, nullable=True)
    last_checked_at = Column(DateTime, nullable=True)
    last_ok_at = Column(DateTime, nullable=True)
    last_error_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
