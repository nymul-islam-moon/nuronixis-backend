"""accounts tables."""
import uuid
from sqlalchemy import BigInteger, Column, Integer, Boolean, String, DateTime, ForeignKey, Text, Numeric
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship
from datetime import datetime
from app.core.database import Base
from app.core.secret_box import EncryptedText



class Admin(Base):
    __tablename__ = "admins"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    email = Column(String, unique=True, index=True)
    password = Column(String)
    full_name = Column(String, nullable=True)
    # super_admin: everything. manager: a sales account that registers Pages and sells subscriptions;
    # it only reaches /api/manager/* (see core/auth.get_current_admin / get_current_manager).
    role = Column(String(16), nullable=False, default="super_admin", server_default="super_admin")
    phone = Column(String(30), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Page(Base):
    __tablename__ = "pages"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)

    # page_name is set from Meta on connect; null before that
    page_name = Column(String, nullable=True)
    # Bot Tester: may test customers create (real, removable) orders on this Page?
    # Off by default; only an admin switches it on, for the admin's own test Page.
    tester_orders_allowed = Column(Boolean, default=False, nullable=False, server_default="false")
    # Lifetime totals of orders the owner confirmed. Kept here so they survive when the orders themselves leave
    # the system (daily export, Sync, cleanup): see order_totals.record_completed.
    orders_completed = Column(BigInteger, nullable=False, default=0, server_default="0")
    sales_completed = Column(Numeric(14, 2), nullable=False, default=0, server_default="0")
    customers_completed = Column(BigInteger, nullable=False, default=0, server_default="0")   # different customers served
    # The manager who registered this Page (null = registered by the super admin).
    manager_id = Column(UUID(as_uuid=True), ForeignKey("admins.id", ondelete="SET NULL"), nullable=True, index=True)
    # N61 — the page's Facebook profile photo, copied to our storage on connect
    # (file name under media/page-photos/); Meta's own link expires.
    profile_picture = Column(String, nullable=True)
    profile_picture_checked_at = Column(DateTime, nullable=True)
    page_url = Column(String, nullable=True)
    page_description = Column(Text, nullable=True)

    # Page login credentials (separate from Meta credentials)
    page_username = Column(String, nullable=False, unique=True, index=True)
    page_password_hash = Column(String, nullable=False)
    page_login_token = Column(String, nullable=True)

    # Meta API credentials (backend-only, never shown to LLM) — null until admin connects Meta
    meta_app_id = Column(String, nullable=True)
    meta_app_secret = Column(EncryptedText, nullable=True)
    meta_page_id = Column(String, nullable=True, index=True)
    meta_page_access_token = Column(EncryptedText, nullable=True)
    meta_webhook_verify_token = Column(String, nullable=True)

    # Meta connection status
    is_meta_connected = Column(Boolean, default=False)
    meta_connection_verified_at = Column(DateTime, nullable=True)
    # How the Page was connected ('oauth' = owner via Facebook Login for
    # Business, 'manual' = admin pasted a token) and by which Facebook user
    # (needed for Meta's deauthorize / data-deletion callbacks).
    meta_connected_via = Column(Text, nullable=True)
    meta_connected_by_fb_user_id = Column(Text, nullable=True, index=True)
    # Set when Meta rejects the token or the user removes the app; the owner
    # sees the reason and a Reconnect button. meta_page_id is kept.
    meta_disconnect_reason = Column(Text, nullable=True)
    meta_disconnected_at = Column(DateTime, nullable=True)
    # Business Portfolio that owns the Page (its primary_page is this Page),
    # read from /me/businesses at connect time. Shown to the admin so they can
    # see which business runs a page and whether Meta has verified it.
    meta_business_id = Column(Text, nullable=True)
    meta_business_name = Column(Text, nullable=True)
    meta_business_verification_status = Column(Text, nullable=True)
    meta_business_primary_page_id = Column(Text, nullable=True)

    # LLM status — toggled by admin only. Starts OFF so a freshly registered
    # page can't reply to customers before admin assigns a subscription and
    # explicitly flips the toggle. Runtime gate (_llm_gate_check) blocks
    # replies anyway when subscription is missing, but keeping the default
    # off keeps the admin UI honest.
    llm_enabled = Column(Boolean, default=False, nullable=False, index=True)
    # Who switched the bot off: a list of "admin", "manager", "page" (each role manages only its own entry).
    # The bot answers only when llm_enabled (subscription) is on AND this list is empty.
    bot_off_by = Column(JSONB, default=list, nullable=False)


    # When true, every inbound customer message + outbound bot reply on this
    # page is appended to backend/logs/{page_username}/{psid}/conversation.log
    # for debugging / auditing. Off by default; admin flips it per page.

    # S2.M2 (pivoted) — monotonically-incrementing session generation.
    # Every access + refresh token issued for this page embeds the current
    # value; auth rejects tokens whose embedded epoch is stale. Bumped on
    # admin-triggered password reset so every existing session dies.
    session_epoch = Column(Integer, default=0, nullable=False)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    business_profile = relationship("BusinessProfile", back_populates="page", uselist=False)


class BusinessProfile(Base):
    """Single source of truth for anything an end customer asks about the shop.
    Only fields customers actually ask about live here: location, delivery,
    payment methods, and the auto-generated catalog summary."""
    __tablename__ = "business_profiles"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id"), nullable=False, unique=True, index=True)

    business_address = Column(Text, nullable=True)
    # Contact number surfaced to end customers for order-related queries
    # (post-approval confirmation message, etc). Distinct from any
    # accepted_payment_methods number, which is a payment account.
    contact_phone = Column(String(11), nullable=True)
    # Single global delivery charge — the default applied to any area not overridden.
    delivery_charge_default = Column(Numeric, nullable=True)
    # Optional area-specific overrides: [{"area": "Dhaka", "charge": 60}, ...]
    delivery_area_overrides = Column(JSONB, default=list)
    max_delivery_days = Column(Integer, nullable=True)
    # Cash-on-delivery toggle. When true, customers asking for COD are quoted
    # the delivery charge (area-resolved) as the advance amount to send via
    # one of the accepted_payment_methods entries.
    cod_enabled = Column(Boolean, default=False, nullable=False)
    # Array shape: [{"method": "bkash"|"nagad"|"rocket"|"cod"|"card"|"bank",
    #                "number": "017..."|null}]. COD/card entries may have null number.
    accepted_payment_methods = Column(JSONB, default=list)

    # Page owner selects what type of business this is during first-login setup.
    # Keys must match app.services.business_types.BUSINESS_TYPES[*]["key"].
    # e.g. ["clothing_fashion", "electronics"]
    business_types = Column(JSONB, default=list)
    # Optional, in the owner's words: "What do you mainly sell?" ("tea", "rice, oil and spices"). Helps the AI
    # read customers' questions; the products themselves still decide every answer.
    main_products = Column(String(300), nullable=True)


    # Backorder — when true, an order that asks for more than available stock
    # is split into a normal line (available qty) plus a preorder line (excess).
    # When false, such an order is refused with a "reduce quantity" reply.
    backorder_enabled = Column(Boolean, default=False, nullable=False)
    # Days added on top of max_delivery_days when quoting a preorder ETA.
    backorder_extra_days = Column(Integer, default=7, nullable=False)

    # Page owner chooses which BD address fields to collect in checkout and
    # which are required. Array shape (order preserved for display):
    # [{"key": "district"|"upazila"|"union_area"|"post_code"|
    #          "street_address"|"landmark",
    #   "enabled": bool, "required": bool}]
    # Invariant: required implies enabled; at least one enabled entry.
    address_field_config = Column(JSONB, default=list)

    # Terms & Conditions acceptance. Save is gated on this being True. Once
    # accepted, stays accepted; timestamp records the first acceptance.
    terms_accepted = Column(Boolean, default=False, nullable=False)
    terms_accepted_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    page = relationship("Page", back_populates="business_profile")


class MetaDeletionRequest(Base):
    """A data-deletion request Meta sent for a Facebook user (POST
    /api/meta/data-deletion). Meta shows the user the confirmation code and
    a status URL, so rows are kept (status pending -> completed)."""
    __tablename__ = "meta_deletion_requests"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    confirmation_code = Column(String(64), unique=True, index=True, nullable=False)
    fb_user_id = Column(Text, nullable=False, index=True)
    status = Column(String(16), nullable=False, default="pending")
    pages_affected = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    completed_at = Column(DateTime, nullable=True)


class AccountDeletionRequest(Base):
    """A Page owner's request to delete their own account. The admin approves or rejects it; only an
    approved, unexpired request lets the owner use "Delete my account" (see
    pages/services/deletion_request_service). One row per Page; it goes with the Page."""
    __tablename__ = "account_deletion_requests"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=False, unique=True, index=True)
    status = Column(String(16), nullable=False, default="pending")      # pending | approved | rejected
    requested_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    decided_at = Column(DateTime, nullable=True)
    decided_by = Column(String, nullable=True)                          # admin email
    expires_at = Column(DateTime, nullable=True)                        # approved requests only
    note = Column(Text, nullable=True)                                  # the admin's reason when rejected


class ManagerRequest(Base):
    """What a manager asks the super admin to do: assign a subscription, top up messages, or delete a Page.
    Nothing happens until the super admin approves (core: services/manager_request_service)."""
    __tablename__ = "manager_requests"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    manager_id = Column(UUID(as_uuid=True), ForeignKey("admins.id", ondelete="CASCADE"), nullable=False, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = Column(String(24), nullable=False)               # subscription_assign | subscription_topup | page_delete
    data = Column(JSONB, nullable=False, default=dict)      # pack code, products, messages, payment method/ref/amount, note
    status = Column(String(16), nullable=False, default="pending", index=True)   # pending | approved | rejected
    note = Column(Text, nullable=True)                      # the super admin's reason when rejected
    decided_by = Column(String, nullable=True)
    decided_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
