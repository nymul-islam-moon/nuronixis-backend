"""billing tables."""
import uuid
from sqlalchemy import Column, Integer, Boolean, String, DateTime, ForeignKey, Text, Numeric, Enum as SAEnum, Index
from sqlalchemy.dialects.postgresql import UUID, JSONB
from datetime import datetime
from app.core.database import Base



class BundlePack(Base):
    """S6.M6 — unified subscription package (Appendix F). One purchase grants
    server_days + upload_slots + messages atomically. Slider on the purchase
    page lets the merchant trade product slots for extra messages at
    msg_per_skipped_product ratio; catalog persists across purchases."""
    __tablename__ = "bundle_packs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    code = Column(String, unique=True, index=True, nullable=False)  # trial | starter | growth | pro
    name = Column(String, nullable=False)
    price_bdt = Column(Integer, nullable=False)             # BDT, whole units (no cents)
    duration_days = Column(Integer, nullable=False)         # server access days granted
    base_messages = Column(Integer, nullable=False)         # messages when slider at max_products
    max_products = Column(Integer, nullable=False)          # slider upper bound (upload slots)
    msg_per_skipped_product = Column(Integer, nullable=False, default=0)  # bonus msg per unused slot
    is_active = Column(Boolean, default=True, nullable=False)   # can be assigned to pages
    show_on_home = Column(Boolean, default=True, nullable=False)  # listed in the shop owner's plan list
    # Optional rule: shown only to Pages that have been with us at least this many days (null = every Page)
    min_days_with_us = Column(Integer, nullable=True)
    sort_order = Column(Integer, default=0, nullable=False)     # display order
    description = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class GlobalConfig(Base):
    """S6.M6 — singleton key/value store for cross-cutting subscription config
    (grace_period_days, Bangla halt/grace message templates). One row per key.
    Read via GlobalConfig.get(key) helper; admin edits via a small settings UI
    (shipped alongside the BundlePack CRUD)."""
    __tablename__ = "global_config"

    key = Column(String, primary_key=True)
    value = Column(Text, nullable=False)
    description = Column(Text, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class PageAccount(Base):
    """One row per page — tracks the merchant's SKU balances and lifecycle state.
    See blueprint section 7 (Page Account)."""
    __tablename__ = "page_accounts"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=False, unique=True, index=True)

    # Server access — days paid, drives HALTED→GRACE transition (S6.M14)
    server_paid_until = Column(DateTime, nullable=True)

    # Product upload slots — reset per subscription cycle (Appendix F.4)
    product_slots_purchased = Column(Integer, default=0, nullable=False)
    product_slots_used = Column(Integer, default=0, nullable=False)

    # Messenger message balance — reset per subscription cycle
    messages_remaining = Column(Integer, default=0, nullable=False)
    messages_depleted_at = Column(DateTime, nullable=True)

    # Catalog lifecycle
    catalog_status = Column(
        SAEnum("new", "active", "messages_depleted", "access_lapsed", "deleted",
               name="catalog_status_enum"),
        default="new", nullable=False, index=True,
    )
    # new | active | messages_depleted | access_lapsed | deleted

    # Subscription snapshot (S6.M10 — Appendix F). Populated when admin assigns
    # a BundlePack via POST /api/admin/pages/{id}/subscription. Stored as plain
    # strings so bundle pack edits/deletes never affect live page data.
    bundle_pack_code = Column(String, nullable=True)
    bundle_pack_name = Column(String, nullable=True)
    messages_total_granted = Column(Integer, nullable=True)  # full grant at last assignment (for progress bar)
    subscription_state = Column(
        SAEnum("inactive", "active", "halted", "grace",
               name="subscription_state_enum"),
        default="inactive", nullable=False, index=True,
    )
    # inactive | active | halted | grace
    selected_products = Column(Integer, nullable=True)      # slider value at last assignment
    grace_started_at = Column(DateTime, nullable=True)      # set when subscription_state → grace (S6.M14)

    # Owner-initiated hard delete is off by default. Admin flips this ON for a
    # single delete, the owner deletes, admin flips it back OFF.
    delete_button_enabled = Column(Boolean, default=False, nullable=False)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Purchase(Base):
    """Immutable audit log of every SKU purchase (server access, product pack, message pack).
    See blueprint section 7 (Purchase audit log)."""
    __tablename__ = "purchases"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=False, index=True)
    sku_type = Column(String, nullable=False, index=True)   # bundle_pack (only post-S6.C1)
    sku_ref_id = Column(UUID(as_uuid=True), nullable=False)  # loose FK to the catalog table

    amount_paid_cents = Column(Integer, nullable=False)
    payment_method = Column(
        SAEnum("cash", "bkash", "nagad", "bank_transfer", "other",
               name="payment_method_enum"),
        nullable=False,
    )   # cash | bkash | nagad | bank_transfer | other
    payment_ref = Column(String, nullable=True)
    payment_note = Column(Text, nullable=True)

    # Snapshot of what was granted (survives catalog edits)
    granted_product_slots = Column(Integer, default=0, nullable=False)
    granted_messages = Column(Integer, default=0, nullable=False)
    granted_server_days = Column(Integer, default=0, nullable=False)

    created_at = Column(DateTime, default=datetime.utcnow, index=True)


class SubscriptionPeriod(Base):
    """One row per plan the page has ever bought. History is retained — a
    period is never mutated after it expires, so the owner and admin can look
    back at exactly what each plan granted.

    Policy (v4, locked): no upgrades and no rollover. A period is created when
    the admin assigns a pack, runs until `ends_at`, and forfeits any unused
    balance at expiry. Mid-period the owner may top up messages/slots, which
    adds ledger rows against THIS period and never moves `ends_at`.
    """
    __tablename__ = "subscription_periods"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=False, index=True)

    # Snapshot of the pack at purchase time — survives catalog edits/deletes.
    pack_code = Column(String, nullable=True)
    pack_name = Column(String, nullable=True)
    pack_snapshot_json = Column(JSONB, nullable=True)

    starts_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    ends_at = Column(DateTime, nullable=False, index=True)
    status = Column(
        SAEnum("active", "expired", name="period_status_enum"),
        default="active", nullable=False, index=True,
    )

    created_by_admin_id = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)

    __table_args__ = (
        Index("ix_subscription_periods_page_status", "page_id", "status"),
    )


class EntitlementLedger(Base):
    """Append-only truth for message + product-slot balances.

    Never updated, never deleted — every grant, top-up, consume and refund is
    one row. `PageAccount.messages_remaining` / `product_slots_*` stay as
    cached projections for the hot path; this table is what the subscription
    history view reads and what any balance dispute is settled against.
    """
    __tablename__ = "entitlement_ledger"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=False, index=True)
    period_id = Column(UUID(as_uuid=True),
                       ForeignKey("subscription_periods.id", ondelete="CASCADE"),
                       nullable=False, index=True)

    kind = Column(
        SAEnum("product_slot", "message", name="ledger_kind_enum"),
        nullable=False, index=True,
    )
    delta = Column(Integer, nullable=False)   # +grant / -consume
    reason = Column(
        SAEnum("initial_grant", "admin_topup", "upload_consume",
               "failed_product_refund", "message_consume",
               name="ledger_reason_enum"),
        nullable=False, index=True,
    )

    ref_id = Column(UUID(as_uuid=True), nullable=True)   # purchase / product / job
    note = Column(Text, nullable=True)                   # admin note on top-ups
    created_by_admin_id = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)

    __table_args__ = (
        Index("ix_entitlement_ledger_period_kind", "period_id", "kind"),
    )


class PageCostSummary(Base):
    """Lightweight per-page, per-subscription-period cost aggregate. Replaces
    the old per-call cost_logs table — one upserted row instead of N rows per
    product, so it stays cheap regardless of catalog volume.

    Updated by the enrichment pipeline (per-product cost, contributes to
    total + max/min) and the bulk adaptive ingest pipeline (per-batch cost,
    contributes to total only — no single-product cost exists there).
    """
    __tablename__ = "page_cost_summary"

    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     primary_key=True)
    subscription_period_id = Column(UUID(as_uuid=True),
                                    ForeignKey("subscription_periods.id", ondelete="CASCADE"),
                                    primary_key=True)

    total_cost_usd = Column(Numeric(12, 6), nullable=False, default=0)
    total_cost_bdt = Column(Numeric(12, 4), nullable=False, default=0)

    max_cost_usd = Column(Numeric(12, 6), nullable=True)
    max_cost_bdt = Column(Numeric(12, 4), nullable=True)
    max_product_id = Column(UUID(as_uuid=True), nullable=True)

    min_cost_usd = Column(Numeric(12, 6), nullable=True)
    min_cost_bdt = Column(Numeric(12, 4), nullable=True)
    min_product_id = Column(UUID(as_uuid=True), nullable=True)

    product_count = Column(Integer, nullable=False, default=0)

    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
