"""Home page content the super admin manages: frequently asked questions (English and Bangla) and shop reviews."""
import uuid
from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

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


class ShopReview(Base):
    """A shop owner's review of Nuronixis (one per Page). Hidden from the home page until the super admin
    publishes it; the super admin may only fix spelling in the text (`edited_by_admin` marks that)."""
    __tablename__ = "shop_reviews"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"), nullable=False, unique=True)
    stars = Column(Integer, nullable=False)
    text = Column(Text, nullable=False)
    photo = Column(String(64), nullable=True)               # file name under media/site/reviews/
    status = Column(String(12), nullable=False, default="waiting", index=True)   # waiting | published | hidden
    edited_by_admin = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    published_at = Column(DateTime, nullable=True)

    page = relationship("Page", lazy="joined")
