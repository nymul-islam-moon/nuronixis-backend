"""Google Sheet connections (order records) and the system's scheduled jobs."""
import uuid
from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.database import Base
from app.core.secret_box import EncryptedText


class GoogleSheetLink(Base):
    """One Google account connected with "Connect Google Sheet", and the spreadsheet the app made in it.

    A shop owner's link (page_id set) holds that Page's order records; the super admin's link (is_admin)
    holds the customers of every Page. The app may only open files it created there (drive.file scope)."""
    __tablename__ = "google_sheet_links"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"), nullable=True, unique=True)
    is_admin = Column(Boolean, nullable=False, default=False, server_default="false")
    google_email = Column(Text, nullable=True)
    refresh_token = Column(EncryptedText, nullable=False)
    spreadsheet_id = Column(Text, nullable=True)
    spreadsheet_url = Column(Text, nullable=True)
    connected_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_export_at = Column(DateTime, nullable=True)
    last_error = Column(Text, nullable=True)
    last_fetch_at = Column(DateTime, nullable=True)     # the owner's last "Fetch from sheet"


class ScheduledJob(Base):
    """A job the system runs every day at a set time (Bangladesh time), set by the super admin.

    options holds the job's own settings (for the order export: how long orders of Pages without a sheet
    stay, how long fetched orders stay, how often an owner may fetch)."""
    __tablename__ = "scheduled_jobs"

    key = Column(String(40), primary_key=True)
    daily_time = Column(String(5), nullable=False, default="00:00")      # HH:MM, Bangladesh time
    options = Column(JSONB, nullable=False, default=dict)
    next_run_at = Column(DateTime, nullable=True)                         # UTC
    running_since = Column(DateTime, nullable=True)
    last_run_at = Column(DateTime, nullable=True)
    last_status = Column(String(12), nullable=True)                       # ok | partial | failed
    last_summary = Column(JSONB, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
