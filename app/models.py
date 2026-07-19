import uuid
from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, Text, Numeric, Boolean, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship
from datetime import datetime
from pgvector.sqlalchemy import Vector
from app.database import Base

EMBEDDING_DIM = 3072


class Admin(Base):
    __tablename__ = "admins"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True)
    password = Column(String)
    full_name = Column(String, nullable=True)
    role = Column(String, default="moderator")  # super_admin, moderator, support
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Customer(Base):
    __tablename__ = "customers"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)

    # Authentication
    email = Column(String, unique=True, index=True, nullable=False)
    password = Column(String, nullable=False)

    # Company contact info
    company_name = Column(String, nullable=False)
    primary_contact_name = Column(String, nullable=True)
    primary_contact_phone = Column(String, nullable=True)
    primary_contact_email = Column(String, nullable=True)

    # Company info
    company_address = Column(Text, nullable=True)
    company_city = Column(String, nullable=True)
    company_country = Column(String, nullable=True)
    company_phone = Column(String, nullable=True)
    tax_id = Column(String, nullable=True)

    # Subscription metadata
    total_pages_quota = Column(Integer, default=5)
    total_active_pages = Column(Integer, default=0)
    billing_email = Column(String, nullable=True)
    billing_address = Column(Text, nullable=True)

    # System settings (customer-wide defaults)
    default_timezone = Column(String, default="Asia/Dhaka")
    default_language = Column(String(2), default="bn")  # bn or en
    notifications_email_enabled = Column(Boolean, default=True)

    # Account status
    account_status = Column(String, default="active")  # active, suspended, inactive
    account_verified = Column(Boolean, default=False)
    verification_token = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    pages = relationship("Page", back_populates="customer")


class Page(Base):
    __tablename__ = "pages"

    id = Column(Integer, primary_key=True, index=True)
    customer_id = Column(UUID(as_uuid=True), ForeignKey("customers.id"), nullable=False, index=True)

    # Page identity (from Meta)
    page_name = Column(String, nullable=False)
    page_url = Column(String, nullable=True)
    page_description = Column(Text, nullable=True)

    # Page login credentials (separate from Meta credentials)
    page_username = Column(String, nullable=False, unique=True, index=True)
    page_password_hash = Column(String, nullable=False)
    page_login_token = Column(String, nullable=True)

    # Meta API credentials (backend-only, never shown to LLM)
    meta_app_id = Column(String, nullable=False)
    meta_app_secret = Column(String, nullable=False)
    meta_page_id = Column(String, nullable=False, index=True)
    meta_page_access_token = Column(Text, nullable=False)
    meta_webhook_verify_token = Column(String, nullable=False)

    # Meta connection status
    is_meta_connected = Column(Boolean, default=False)
    meta_connection_verified_at = Column(DateTime, nullable=True)

    # LLM status (key field for subscription model)
    llm_enabled = Column(Boolean, default=False, index=True)
    llm_activated_at = Column(DateTime, nullable=True)
    llm_expires_at = Column(DateTime, nullable=True, index=True)

    # Page active status
    is_active = Column(Boolean, default=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    customer = relationship("Customer", back_populates="pages")
    business_profile = relationship("BusinessProfile", back_populates="page", uselist=False)
    llm_subscriptions = relationship("LLMSubscription", back_populates="page")


class BusinessProfile(Base):
    __tablename__ = "business_profiles"

    id = Column(Integer, primary_key=True, index=True)
    page_id = Column(Integer, ForeignKey("pages.id"), nullable=False, unique=True, index=True)

    # Business identity
    business_name = Column(String, nullable=False)
    business_type = Column(String, nullable=True)
    owner_name = Column(String, nullable=True)
    owner_phone = Column(String, nullable=True)
    owner_email = Column(String, nullable=True)

    # Business contact
    business_address = Column(Text, nullable=True)
    business_phone = Column(String, nullable=True)
    business_email = Column(String, nullable=True)
    website_url = Column(String, nullable=True)
    social_media = Column(JSONB, default=dict)  # {"instagram": "...", "tiktok": "...", "whatsapp": "..."}

    # Business hours
    business_hours = Column(Text, nullable=True)  # "9AM-9PM daily"
    business_hours_json = Column(JSONB, nullable=True)  # {"monday": {"open": "09:00", "close": "21:00"}, ...}

    # Business policies
    return_policy = Column(Text, nullable=True)
    cancellation_policy = Column(Text, nullable=True)
    warranty_policy = Column(Text, nullable=True)
    additional_terms = Column(Text, nullable=True)

    # Delivery settings
    delivery_available = Column(Boolean, default=True)
    delivery_charge_inside = Column(Numeric, nullable=True)
    delivery_charge_outside = Column(Numeric, nullable=True)
    max_delivery_days = Column(Integer, nullable=True)
    free_delivery_threshold = Column(Numeric, nullable=True)

    # Payment settings
    accepted_payment_methods = Column(JSONB, default=dict)  # {"bkash": "01786287789", "nagad": "...", "card": true}
    cod_enabled = Column(Boolean, default=False)
    payment_terms = Column(Text, nullable=True)

    # Stock management
    stock_management_enabled = Column(Boolean, default=False)

    # Catalog auto-generated (from product uploads)
    catalog_summary_bn = Column(Text, nullable=True)
    catalog_summary_en = Column(Text, nullable=True)
    total_products_count = Column(Integer, default=0)
    last_catalog_update = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    page = relationship("Page", back_populates="business_profile")


class Plan(Base):
    """Reusable subscription plan template (super_admin-managed).
    A subscription copies its price/duration/limits at creation for historical stability."""
    __tablename__ = "plans"

    id = Column(Integer, primary_key=True, index=True)
    code = Column(String, unique=True, index=True, nullable=False)  # e.g. "starter_7d"
    display_name = Column(String, nullable=False)
    price_cents = Column(Integer, nullable=False)  # integer cents (e.g. 500000 = 5,000.00 BDT)
    currency = Column(String, default="BDT", nullable=False)
    duration_days = Column(Integer, nullable=False)
    monthly_message_limit = Column(Integer, nullable=True)  # NULL = unlimited
    monthly_upload_limit = Column(Integer, nullable=True)
    max_concurrent_conversations = Column(Integer, nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class LLMSubscription(Base):
    __tablename__ = "llm_subscriptions"

    id = Column(Integer, primary_key=True, index=True)
    page_id = Column(Integer, ForeignKey("pages.id"), nullable=False, index=True)

    # Optional FK to the Plan template it was created from.
    # NOTE: Because Base.metadata.create_all() only creates missing tables,
    # adding this column to an existing llm_subscriptions table requires a
    # DROP TABLE llm_subscriptions CASCADE in dev (see CLAUDE.md).
    plan_id = Column(Integer, ForeignKey("plans.id"), nullable=True, index=True)

    # Subscription plan (denormalized snapshot at creation-time for history)
    plan_name = Column(String, nullable=False)  # starter_7d, pro_15d, premium_30d, enterprise_custom
    plan_duration_days = Column(Integer, nullable=False)

    # Pricing
    plan_price = Column(Numeric, nullable=False)
    currency = Column(String, default="BDT")

    # Subscription lifecycle
    status = Column(String, default="pending_approval", index=True)  # pending_approval, active, expired, cancelled, suspended
    activated_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=True, index=True)
    cancelled_at = Column(DateTime, nullable=True)

    # Approval workflow
    requested_by_customer_id = Column(UUID(as_uuid=True), ForeignKey("customers.id"), nullable=True)
    approved_by_admin_id = Column(Integer, ForeignKey("admins.id"), nullable=True)
    approval_notes = Column(Text, nullable=True)
    approval_timestamp = Column(DateTime, nullable=True)

    # Usage limits
    monthly_message_limit = Column(Integer, default=0)  # 0 = unlimited
    monthly_product_upload_limit = Column(Integer, default=0)
    max_concurrent_conversations = Column(Integer, default=100)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    page = relationship("Page", back_populates="llm_subscriptions")
    plan = relationship("Plan")
    payments = relationship("Payment", back_populates="subscription", cascade="all, delete-orphan")


class Payment(Base):
    """Manual cash-flow payment record — recorded by an admin against a subscription.
    Multiple payments can add up to satisfy a plan's price."""
    __tablename__ = "payments"

    id = Column(Integer, primary_key=True, index=True)
    subscription_id = Column(Integer, ForeignKey("llm_subscriptions.id"), nullable=False, index=True)
    amount_cents = Column(Integer, nullable=False)
    currency = Column(String, default="BDT", nullable=False)
    method = Column(String, nullable=False)  # cash | bkash | nagad | bank_transfer | other
    receipt_ref = Column(String, nullable=True)
    note = Column(Text, nullable=True)
    received_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    recorded_by_admin_id = Column(Integer, ForeignKey("admins.id"), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    subscription = relationship("LLMSubscription", back_populates="payments")


class LLMUsageLog(Base):
    __tablename__ = "llm_usage_logs"

    id = Column(Integer, primary_key=True, index=True)
    page_id = Column(Integer, ForeignKey("pages.id"), nullable=False, index=True)

    # Usage metrics
    messages_processed = Column(Integer, default=1)
    products_uploaded = Column(Integer, default=0)
    conversations_started = Column(Integer, default=1)

    # Cost tracking
    api_calls_count = Column(Integer, nullable=True)
    tokens_used = Column(Integer, nullable=True)
    cost_usd = Column(Numeric, nullable=True)

    # Monthly aggregation
    year_month = Column(String(7), index=True)  # "2026-07"
    messages_this_month = Column(Integer, default=1)
    cost_this_month = Column(Numeric, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)


class AdminAction(Base):
    __tablename__ = "admin_actions"

    id = Column(Integer, primary_key=True, index=True)
    admin_id = Column(Integer, ForeignKey("admins.id"), nullable=False, index=True)
    action_type = Column(String, nullable=False)  # activate_llm, deactivate_llm, approve_subscription, etc.
    target_type = Column(String, nullable=False)  # page, customer, subscription
    target_id = Column(String, nullable=False)
    action_details = Column(JSONB, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)


class Product(Base):
    __tablename__ = "products"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    customer_id = Column(UUID(as_uuid=True), ForeignKey("customers.id"), index=True)
    product_name = Column(Text)
    category = Column(Text, index=True)
    price = Column(Numeric)
    discount_price = Column(Numeric, nullable=True)
    stock = Column(Integer)
    description = Column(Text)
    post_link = Column(Text)                             # social media post link (mandatory)
    attributes = Column(JSONB, default=dict)          # extra CSV columns, as-is
    search_text = Column(Text)                          # LLM-normalized, enriched, embedded
    embedding = Column(Vector(EMBEDDING_DIM))
    enriched_metadata = Column(JSONB, default=dict)    # semantic synonyms, translations, Banglish variants
    is_admin_test = Column(Boolean, default=False, index=True)  # admin test data isolation flag

    # Model version tracking for audit trail and compatibility
    llm_model_used = Column(String, nullable=True)      # e.g., "gpt-4o", set during normalize+enrich
    embedding_model_used = Column(String, nullable=True)  # e.g., "text-embedding-3-large", set during embedding

    # Optimistic locking for concurrent stock updates (replaces pessimistic locking)
    version = Column(Integer, default=0)                # incremented on each update

    # Admin approval workflow: products default to pending_review until approved
    status = Column(String, default="approved", index=True)  # pending_review|approved|rejected

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ProductSchema(Base):
    """One row per customer: the union of per-category field maps built up across uploads."""
    __tablename__ = "product_schemas"

    id = Column(Integer, primary_key=True, index=True)
    customer_id = Column(UUID(as_uuid=True), ForeignKey("customers.id"), unique=True, index=True)
    schema = Column(JSONB, default=dict)                # { "category": {"fields": [...]}, ... }
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class SeedPhrase(Base):
    """Table 1 — static, hardcoded, seeded at startup (see app.intent.seed_static_phrases).
    Fast pg_trgm fuzzy match for common greetings/bot-probes, checked BEFORE
    IntentCache (Table 2) so these — and their typo/near-typo variants — never
    need an embedding or LLM call. Only covers "greeting"/"identity_probe";
    business_info/off_topic/product_search always require real classification."""
    __tablename__ = "seed_phrases"

    id = Column(Integer, primary_key=True, index=True)
    phrase = Column(Text, unique=True, index=True)       # canonical normalized (lowercase, stripped) phrase
    intent = Column(Text)                                # "greeting" | "identity_probe"
    reply = Column(Text)                                 # ready-made reply (generic opener for greeting)
    created_at = Column(DateTime, default=datetime.utcnow)


class IntentCache(Base):
    """Global (not per-customer) cache of classified non-product-search intents —
    greetings/business-info/off-topic/identity-probe small talk are language
    patterns, not business-specific. product_search is never cached here (see
    app/intent.py)."""
    __tablename__ = "intent_cache"

    id = Column(Integer, primary_key=True, index=True)
    query_text = Column(Text, unique=True, index=True)  # normalized text; also the dedup key —
                                                          # see classify_intent()'s IntegrityError handling
    query_embedding = Column(Vector(EMBEDDING_DIM))
    intent = Column(Text)                                # greeting|business_info|off_topic|identity_probe|product_search
    cached_reply = Column(Text, nullable=True)           # NULL for intent="product_search"
    hit_count = Column(Integer, default=0)
    last_used_at = Column(DateTime, default=datetime.utcnow)
    created_at = Column(DateTime, default=datetime.utcnow)


class ConversationSession(Base):
    """Tracks per-(psid, page) recency so the messenger flow can tell a brand
    new conversation from an active one and pick the right greeting tone."""
    __tablename__ = "conversation_sessions"
    __table_args__ = (UniqueConstraint("psid", "page_id", name="uq_conversation_sessions_psid_page"),)

    id = Column(Integer, primary_key=True, index=True)
    psid = Column(Text, index=True)
    page_id = Column(Text, index=True)
    customer_id = Column(UUID(as_uuid=True), ForeignKey("customers.id"))
    last_message_at = Column(DateTime, default=datetime.utcnow)
    last_intent = Column(Text, nullable=True)
    preferred_language = Column(String(2), nullable=True)  # NULL = default Bangla; "en" = explicitly
                                                             # switched, lifetime-locked once set (see
                                                             # app.intent.get_or_update_session)
    last_search_results = Column(JSONB, nullable=True)  # products shown in the most recent resolved
                                                          # product_search reply (found/similar/choose),
                                                          # used by app.intent.try_resolve_followup() to
                                                          # answer "cheap"/"expensive"/"this one" follow-ups
                                                          # without re-classifying or re-searching
    phase = Column(Text, default="discovery")            # "discovery"|"product_search"|"checkout" —
                                                          # drives the checkout-lock in messenger.py
    awaiting_cancel_confirmation = Column(Boolean, default=False)  # set while the bot is waiting for the
                                                          # customer to answer "cancel your draft order?"
    created_at = Column(DateTime, default=datetime.utcnow)


class UnrecognizedQuery(Base):
    """Ignore table for garbage single words the LLM couldn't make sense of
    (e.g. "asdkfj") — a repeat of the same nonsense word skips Stage 2 (the LLM
    call) entirely via classify_intent()'s early check, same cost-saving shape
    as IntentCache/SeedPhrase."""
    __tablename__ = "unrecognized_queries"

    id = Column(Integer, primary_key=True, index=True)
    query_text = Column(Text, unique=True, index=True)
    hit_count = Column(Integer, default=1)
    last_seen_at = Column(DateTime, default=datetime.utcnow)
    created_at = Column(DateTime, default=datetime.utcnow)


class CustomerProfile(Base):
    """One row per (business, end-customer psid) — persists across orders so a
    repeat customer's saved name/phone/address can be reused for later
    checkouts. Created eagerly on the first Messenger message we receive from a
    given psid (see messenger.process_messaging_event)."""
    __tablename__ = "customer_profiles"
    __table_args__ = (
        UniqueConstraint("business_customer_id", "psid", name="uq_customer_profiles_business_psid"),
    )

    id = Column(Integer, primary_key=True, index=True)
    business_customer_id = Column(UUID(as_uuid=True), ForeignKey("customers.id"), index=True, nullable=False)
    psid = Column(Text, index=True, nullable=False)
    name = Column(Text, nullable=True)
    phone = Column(Text, nullable=True)
    address = Column(Text, nullable=True)
    trust_score = Column(Numeric, default=0)         # penalized on checkout-cancel; used by Block C
    bot_enabled = Column(Boolean, default=True)      # flipped off by Block C to mute abusers/spammers
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Cart(Base):
    """One row per customer's active shopping cart (max 1 per customer at a time).
    Expires 12 hours after the last item was added — hard delete, no soft-expire."""
    __tablename__ = "carts"
    __table_args__ = (UniqueConstraint("customer_profile_id", name="uq_carts_customer_profile"),)

    id = Column(Integer, primary_key=True, index=True)
    customer_profile_id = Column(Integer, ForeignKey("customer_profiles.id"), index=True, nullable=False)
    last_item_added_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class CartItem(Base):
    """One row per item in a cart — multiple items possible per cart."""
    __tablename__ = "cart_items"

    id = Column(Integer, primary_key=True, index=True)
    cart_id = Column(Integer, ForeignKey("carts.id"), index=True, nullable=False)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.id"), nullable=True)
    product_name = Column(Text, nullable=False)
    price = Column(Numeric, nullable=False)
    quantity = Column(Integer, default=1, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class Order(Base):
    """Multi-item order converted from a Cart at checkout. status: draft->pending
    (submitted with txn id)->confirmed/rejected/cancelled. Items stored in OrderItem
    rows (one row per line item from the original Cart)."""
    __tablename__ = "orders"

    id = Column(Integer, primary_key=True, index=True)
    customer_profile_id = Column(Integer, ForeignKey("customer_profiles.id"), index=True, nullable=False)
    total_price = Column(Numeric, nullable=False)    # sum of all OrderItem line totals + delivery_charge
    delivery_zone = Column(Text, nullable=True)      # "inside" | "outside"
    delivery_charge = Column(Numeric, nullable=True)
    transaction_id = Column(Text, nullable=True)
    status = Column(Text, default="draft")           # draft|pending|confirmed|rejected|cancelled
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    items = relationship("OrderItem", back_populates="order")


class OrderItem(Base):
    """One line item in an Order (snapshot of a CartItem at checkout time)."""
    __tablename__ = "order_items"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(Integer, ForeignKey("orders.id"), index=True, nullable=False)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.id"), nullable=True)
    product_name = Column(Text, nullable=False)      # snapshot
    price = Column(Numeric, nullable=False)          # snapshot
    quantity = Column(Integer, default=1, nullable=False)

    order = relationship("Order", back_populates="items")


class UploadJob(Base):
    __tablename__ = "upload_jobs"

    id = Column(Integer, primary_key=True, index=True)
    customer_id = Column(UUID(as_uuid=True), ForeignKey("customers.id"), index=True)
    status = Column(String, default="pending")          # pending/processing/done/failed
    total = Column(Integer, default=0)
    processed = Column(Integer, default=0)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
