"""ops tables."""
import uuid
from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, Text
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship
from datetime import datetime
from app.core.database import Base




# ── Log Portal / System Monitor (N50) ─────────────────────────────────────

class SystemErrorGroup(Base):
    """One row per distinct error (fingerprint = source + type + code
    location). Repeats only bump `count` / `last_seen`, so a crash loop is
    one row, not thousands. Pruned after 7 days without a new occurrence."""
    __tablename__ = "system_errors"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    fingerprint = Column(String(64), unique=True, index=True, nullable=False)
    source = Column(String(16), nullable=False, index=True)       # backend | worker | frontend
    error_type = Column(String(200), nullable=False)
    message = Column(Text, nullable=False)
    location = Column(Text, nullable=True)
    traceback = Column(Text, nullable=True)
    last_request_id = Column(String(64), nullable=True)
    count = Column(Integer, nullable=False, default=1)
    first_seen = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_seen = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)


class OpsToken(Base):
    """Access token for the Bot Tester API (/api/ops/tester/*).
    Only the SHA-256 of the token is stored; the token itself is shown once."""
    __tablename__ = "ops_tokens"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(100), nullable=False)
    token_hash = Column(String(64), unique=True, index=True, nullable=False)
    token_prefix = Column(String(16), nullable=False)
    # What the token is for. Only "tester" (the Bot Tester) exists now.
    scope = Column(String(16), nullable=False, default="tester")
    ttl_hours = Column(Integer, nullable=False, default=24)     # chosen lifetime, kept on regenerate
    # Bot Tester tokens may carry a call limit (null = only the lifetime applies).
    max_calls = Column(Integer, nullable=True)
    calls_used = Column(Integer, nullable=False, default=0)
    # The one Page this token may test. Deleting the Page deletes its tokens.
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"), nullable=True, index=True)
    page = relationship("Page", lazy="joined")
    expires_at = Column(DateTime, nullable=False)
    revoked_at = Column(DateTime, nullable=True)
    last_used_at = Column(DateTime, nullable=True)
    last_used_ip = Column(String(64), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class TesterRun(Base):
    """One saved Test Lab run: a scenario or a load test on a test Page. The summary holds the
    report (counts, latency, AI cost); the log file is a one-time download kept at most 1 hour."""
    __tablename__ = "tester_runs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"), nullable=False, index=True)
    token_id = Column(UUID(as_uuid=True), ForeignKey("ops_tokens.id", ondelete="SET NULL"), nullable=True)
    kind = Column(String(12), nullable=False)                     # "scenario" | "load"
    title = Column(String(120), nullable=False)
    status = Column(String(12), nullable=False, default="running")  # running | done | stopped | failed
    params = Column(JSONB, nullable=False, default=dict)
    summary = Column(JSONB, nullable=True)
    # Scenario transcript while it runs and after: message, reply, latency, cost (no step trace).
    messages = Column(JSONB, nullable=True)
    log_file = Column(String(100), nullable=True)                 # file name inside logs/testlab, null once gone
    log_expires_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    finished_at = Column(DateTime, nullable=True)


class OpsAccessLog(Base):
    """Audit trail: every /api/ops/* call made with an access token."""
    __tablename__ = "ops_access_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    token_id = Column(UUID(as_uuid=True), ForeignKey("ops_tokens.id", ondelete="CASCADE"),
                      nullable=False, index=True)
    path = Column(String(300), nullable=False)
    ip = Column(String(64), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)


class AdminNotification(Base):
    """A line in the super admin's Notifications bell (top right of the panel).

    Written when something needs the super admin (today: a manager's request) and removed when it is handled or
    deleted from the bell. `ref_id` is the request it is about; there is no foreign key, so a removed request
    simply leaves an orphan that the list cleans up."""
    __tablename__ = "admin_notifications"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    kind = Column(String(40), nullable=False)               # request_subscription_assign | request_subscription_topup | request_page_delete
    label = Column(String(60), nullable=False)              # the short tag shown in the bell, e.g. "Subscription request"
    title = Column(String(200), nullable=False)
    body = Column(Text, nullable=True)
    link = Column(String(200), nullable=False)              # the panel the Show button opens
    ref_id = Column(UUID(as_uuid=True), nullable=True, index=True)
    # Whose bell: a manager's id, or None for the super admin. A deleted manager takes their notifications along.
    recipient_id = Column(UUID(as_uuid=True), ForeignKey("admins.id", ondelete="CASCADE"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
