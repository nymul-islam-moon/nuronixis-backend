"""ops tables."""
import uuid
from sqlalchemy import Column, Integer, Numeric, String, DateTime, ForeignKey, Text
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship
from datetime import datetime
from app.core.database import Base




class SystemStat(Base):
    """Lifetime totals of the whole system (one row per key): they must not drop when orders are exported or a
    Page is deleted. Keys: orders_completed, sales_completed, customers_completed."""
    __tablename__ = "system_stats"
    key = Column(String, primary_key=True)
    value = Column(Numeric(16, 2), nullable=False, default=0, server_default="0")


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
    """One line in a Notifications bell and on the Notifications page (super admin, manager or Page owner).

    Kept as history for 30 days. `dedupe_key` makes it one line per problem: while the line is open, the same
    problem again only raises `occurrences` and sets it unread again. When the problem ends the line is
    *resolved* (not deleted). `ref_id` is the request it is about (no foreign key: a removed request leaves an
    orphan that the list resolves).

    Whose bell: recipient_id = a manager; recipient_page_id = a Page owner; both empty = the super admin."""
    __tablename__ = "admin_notifications"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    kind = Column(String(40), nullable=False)               # e.g. request_page_delete, ai_api_down, meta_disconnected
    category = Column(String(24), nullable=False, default="requests", server_default="requests")  # requests | meta | subscription | ai | products | system | orders
    severity = Column(String(12), nullable=False, default="info", server_default="info")          # critical | warning | info
    label = Column(String(60), nullable=False)              # the short tag, e.g. "Subscription request"
    title = Column(String(200), nullable=False)
    body = Column(Text, nullable=True)
    link = Column(String(200), nullable=False)              # the panel the Open / Show button opens
    page_id = Column(UUID(as_uuid=True), nullable=True)     # the Page it is about (no foreign key: the line outlives a deleted Page)
    page_name = Column(String(120), nullable=True)
    details = Column(JSONB, nullable=True)                  # key facts for the details view, e.g. {"Plan": "60D"}
    dedupe_key = Column(String(120), nullable=True)
    occurrences = Column(Integer, nullable=False, default=1, server_default="1")
    ref_id = Column(UUID(as_uuid=True), nullable=True, index=True)
    recipient_id = Column(UUID(as_uuid=True), ForeignKey("admins.id", ondelete="CASCADE"), nullable=True)
    recipient_page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"), nullable=True)
    read_at = Column(DateTime, nullable=True)
    resolved_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, nullable=False)
