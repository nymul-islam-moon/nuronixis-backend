import uuid
from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, Text, Numeric, Boolean, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship
from datetime import datetime
from pgvector.sqlalchemy import Vector
from app.core.database import Base

# text-embedding-3-small — used for every product vector and every query
# vector in the adaptive multi-vector pipeline. 1536 dims, ~$0.02 per 1M
# tokens, HNSW index ~half the size of the old -large (3072) setup.
EMBEDDING_DIM = 1536


class Admin(Base):
    __tablename__ = "admins"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    email = Column(String, unique=True, index=True)
    password = Column(String)
    full_name = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Page(Base):
    __tablename__ = "pages"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)

    # page_name is set from Meta on connect; null before that
    page_name = Column(String, nullable=True)
    page_url = Column(String, nullable=True)
    page_description = Column(Text, nullable=True)

    # Page login credentials (separate from Meta credentials)
    page_username = Column(String, nullable=False, unique=True, index=True)
    page_password_hash = Column(String, nullable=False)
    page_login_token = Column(String, nullable=True)

    # Meta API credentials (backend-only, never shown to LLM) — null until admin connects Meta
    meta_app_id = Column(String, nullable=True)
    meta_app_secret = Column(String, nullable=True)
    meta_page_id = Column(String, nullable=True, index=True)
    meta_page_access_token = Column(Text, nullable=True)
    meta_webhook_verify_token = Column(String, nullable=True)

    # Meta connection status
    is_meta_connected = Column(Boolean, default=False)
    meta_connection_verified_at = Column(DateTime, nullable=True)

    # LLM status — toggled by admin only
    llm_enabled = Column(Boolean, default=True, index=True)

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
    return policy, payment methods, and the auto-generated catalog summary.
    stock_management_enabled is internal (order-confirm flow), not exposed."""
    __tablename__ = "business_profiles"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id"), nullable=False, unique=True, index=True)

    business_address = Column(Text, nullable=True)
    # Single global delivery charge — the default applied to any area not overridden.
    delivery_charge_default = Column(Numeric, nullable=True)
    # Optional area-specific overrides: [{"area": "Dhaka", "charge": 60}, ...]
    delivery_area_overrides = Column(JSONB, default=list)
    max_delivery_days = Column(Integer, nullable=True)
    return_policy = Column(Text, nullable=True)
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

    # Internal flag consumed by order-confirmation stock-deduction path (not customer-facing)
    stock_management_enabled = Column(Boolean, default=False)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    page = relationship("Page", back_populates="business_profile")


class ServerAccessTier(Base):
    """SKU 1 — recurring monthly server access. Admin-managed catalog.
    Determines the merchant's catalog ceiling. See blueprint section 6 (Server Access tier)."""
    __tablename__ = "server_access_tiers"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    code = Column(String, unique=True, index=True, nullable=False)  # basic | growth | pro
    display_name = Column(String, nullable=False)
    catalog_max = Column(Integer, nullable=False)   # max products the account can ever hold
    price_cents = Column(Integer, nullable=False)   # monthly price in BDT cents
    duration_days = Column(Integer, nullable=False, default=30)
    description = Column(Text, nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ProductPack(Base):
    """SKU 2 — one-time top-up. Buy N product upload slots.
    Slots are insert-only — deletes never return quota. See blueprint section 6 (Product Pack)."""
    __tablename__ = "product_packs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    code = Column(String, unique=True, index=True, nullable=False)   # e.g. products_100
    display_name = Column(String, nullable=False)
    product_slots = Column(Integer, nullable=False)
    price_cents = Column(Integer, nullable=False)
    description = Column(Text, nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class SkuPriceHistory(Base):
    """S5.M2 — audit trail of price_cents changes across the three SKU
    tables. Insert-only. sku_type ∈ {server_tier, product_pack, message_pack}.
    sku_id is a plain UUID column (not an FK) because it references three
    different tables; sku_code is copied in for readability + so the audit
    survives even if the SKU row is deleted later."""
    __tablename__ = "sku_price_history"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    sku_type = Column(String, nullable=False, index=True)
    sku_id = Column(UUID(as_uuid=True), nullable=False, index=True)
    sku_code = Column(String, nullable=False)
    old_price_cents = Column(Integer, nullable=False)
    new_price_cents = Column(Integer, nullable=False)
    changed_by_admin_id = Column(UUID(as_uuid=True), ForeignKey("admins.id"), nullable=True)
    changed_at = Column(DateTime, default=datetime.utcnow, index=True)


class MessagePack(Base):
    """SKU 3 — one-time top-up. Buy N messenger messages.
    Stackable, never self-expire. See blueprint section 6 (Message Pack)."""
    __tablename__ = "message_packs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    code = Column(String, unique=True, index=True, nullable=False)   # e.g. messages_20k
    display_name = Column(String, nullable=False)
    messages = Column(Integer, nullable=False)
    price_cents = Column(Integer, nullable=False)
    description = Column(Text, nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class BundlePack(Base):
    """S6.M6 — unified subscription package (Appendix F). Replaces the split
    ServerAccessTier + ProductPack + MessagePack model. One purchase grants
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
    is_trial = Column(Boolean, default=False, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)   # show on purchase page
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

    # Server access (SKU 1)
    server_tier_id = Column(UUID(as_uuid=True), ForeignKey("server_access_tiers.id"), nullable=True)
    server_paid_until = Column(DateTime, nullable=True)
    server_status = Column(String, default="lapsed", nullable=False, index=True)  # active | grace | lapsed

    # Products (SKU 2) — insert-only counter
    product_slots_purchased = Column(Integer, default=0, nullable=False)
    product_slots_used = Column(Integer, default=0, nullable=False)

    # Messages (SKU 3) — stacked balance
    messages_remaining = Column(Integer, default=0, nullable=False)
    messages_depleted_at = Column(DateTime, nullable=True)

    # Catalog lifecycle
    catalog_status = Column(String, default="new", nullable=False, index=True)
    # new | active | messages_depleted | access_lapsed | deleted

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    server_tier = relationship("ServerAccessTier")


class Purchase(Base):
    """Immutable audit log of every SKU purchase (server access, product pack, message pack).
    See blueprint section 7 (Purchase audit log)."""
    __tablename__ = "purchases"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=False, index=True)
    sku_type = Column(String, nullable=False, index=True)   # server_access | product_pack | message_pack
    sku_ref_id = Column(UUID(as_uuid=True), nullable=False)  # loose FK to the catalog table

    amount_paid_cents = Column(Integer, nullable=False)
    payment_method = Column(String, nullable=False)   # cash | bkash | nagad | bank_transfer | other
    payment_ref = Column(String, nullable=True)
    payment_note = Column(Text, nullable=True)

    # Snapshot of what was granted (survives catalog edits)
    granted_product_slots = Column(Integer, default=0, nullable=False)
    granted_messages = Column(Integer, default=0, nullable=False)
    granted_server_days = Column(Integer, default=0, nullable=False)

    created_at = Column(DateTime, default=datetime.utcnow, index=True)


class TopUpRequest(Base):
    """Merchant-initiated request to top-up a SKU (server / product pack /
    message pack). Admin reviews and either approves — which records a real
    Purchase via the standard purchase pipeline — or rejects with a note.
    See master plan S6.M3."""
    __tablename__ = "top_up_requests"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=False, index=True)

    # What the merchant wants (same shape as PurchaseCreate)
    sku_type = Column(String, nullable=False, index=True)   # server_access | product_pack | message_pack
    sku_ref_id = Column(UUID(as_uuid=True), nullable=False)  # loose FK to the catalog table
    amount_paid_cents = Column(Integer, nullable=False)
    payment_method = Column(String, nullable=False)          # cash | bkash | nagad | bank_transfer | other
    payment_ref = Column(String, nullable=True)              # bKash trx id, bank ref, etc.
    payment_note = Column(Text, nullable=True)

    # Lifecycle
    status = Column(String, default="pending", nullable=False, index=True)  # pending | approved | rejected | cancelled
    admin_note = Column(Text, nullable=True)                 # admin comment on approve/reject
    reviewed_by_admin_id = Column(UUID(as_uuid=True), ForeignKey("admins.id"), nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    # If approved, the Purchase row that was created (loose FK — no relationship)
    created_purchase_id = Column(UUID(as_uuid=True), nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class CostLog(Base):
    """Per-operation cost row — every LLM/embedding/API call the platform makes.
    Server infrastructure cost (EC2/RDS share) is NOT logged here yet; it will
    be added as a monthly rollup entry once we're on AWS.
    See blueprint section 12 (cost_logs) and section 12.3 R9."""
    __tablename__ = "cost_logs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=True, index=True)

    operation = Column(String, nullable=False, index=True)
    # intent_classify | query_embed | rerank | response_format | enrichment | product_embed | webhook_message

    model = Column(String, nullable=True)             # e.g. gpt-4o-mini, text-embedding-3-small
    tokens_input = Column(Integer, nullable=True)
    tokens_output = Column(Integer, nullable=True)

    cost_usd = Column(Numeric(12, 6), nullable=True)
    cost_bdt = Column(Numeric(12, 4), nullable=False, default=0)

    endpoint = Column(String, nullable=True)          # e.g. /webhook, /upload/enrich
    extra = Column(JSONB, default=dict)               # any per-call metadata

    created_at = Column(DateTime, default=datetime.utcnow, index=True)



class Product(Base):
    """A product row belongs to a single Facebook Page (each Page is a shop
    with its own catalog). One merchant Customer may own several Pages, and
    each Page has its own distinct product list — the same product_name can
    exist on two pages of the same customer without conflict."""
    __tablename__ = "products"
    __table_args__ = (
        UniqueConstraint("page_id", "product_name", name="uq_products_page_product_name"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=False, index=True)
    product_name = Column(Text)
    category = Column(Text, index=True)
    price = Column(Numeric)
    discount_price = Column(Numeric, nullable=True)
    stock = Column(Integer)
    description = Column(Text)
    post_link = Column(Text)                             # social media post link (mandatory)
    attributes = Column(JSONB, default=dict)          # extra CSV columns, as-is
    # Structured LLM enrichment (synonyms/translations/keywords/etc.) —
    # the JSON produced by app.services.adaptive.normalizer.
    enriched_metadata = Column(JSONB, default=dict)
    is_admin_test = Column(Boolean, default=False, index=True)

    # Adaptive multi-vector pipeline
    # tier: thin | normal | heavy — set by the row classifier before normalization
    normalization_tier = Column(String, nullable=True, index=True)
    # status: ok | partial | failed — partial = product saved but with warnings;
    # failed products land in FailedProduct instead
    normalization_status = Column(String, nullable=True, index=True)
    # non-fatal warnings collected during normalization/embedding (truncation, retries, etc.)
    normalization_notes = Column(JSONB, default=list)

    # Per-tier text inputs to the three embedding vectors — stored so we can
    # reprocess without re-running normalization
    identity_text = Column(Text, nullable=True)
    semantic_text = Column(Text, nullable=True)
    full_text = Column(Text, nullable=True)

    vec_identity = Column(Vector(EMBEDDING_DIM), nullable=True)
    vec_semantic = Column(Vector(EMBEDDING_DIM), nullable=True)
    vec_full = Column(Vector(EMBEDDING_DIM), nullable=True)

    # Model version tracking for audit trail and compatibility
    llm_model_used = Column(String, nullable=True)      # e.g., "gpt-4o-mini", set during normalize+enrich
    embedding_model_used = Column(String, nullable=True)  # e.g., "text-embedding-3-small", set during embedding

    # Optimistic locking for concurrent stock updates (replaces pessimistic locking)
    version = Column(Integer, default=0)                # incremented on each update

    # Cost tracking (LLM enrichment + embeddings) — admin-only visibility
    cost_usd = Column(Numeric(12, 6), nullable=True, default=0)  # LLM + embedding cost in USD
    cost_bdt = Column(Numeric(12, 4), nullable=True, default=0)  # LLM + embedding cost in BDT

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class SeedPhrase(Base):
    """Table 1 — static, hardcoded, seeded at startup (see app.intent.seed_static_phrases).
    Fast pg_trgm fuzzy match for common greetings/bot-probes, checked BEFORE
    IntentCache (Table 2) so these — and their typo/near-typo variants — never
    need an embedding or LLM call. Only covers "greeting"/"identity_probe";
    business_info/off_topic/product_search always require real classification."""
    __tablename__ = "seed_phrases"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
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

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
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
    new conversation from an active one and pick the right greeting tone.
    page_id is the internal Page UUID (not the Meta page id) so a merchant
    who reuses the same PSID across two of their pages gets two sessions."""
    __tablename__ = "conversation_sessions"
    __table_args__ = (UniqueConstraint("psid", "page_id", name="uq_conversation_sessions_psid_page"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    psid = Column(Text, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"), index=True)
    last_message_at = Column(DateTime, default=datetime.utcnow)
    last_intent = Column(Text, nullable=True)
    # S8.C3 — preferred_language column removed; replies are always Bangla per
    # section-1 non-negotiable.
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

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    query_text = Column(Text, unique=True, index=True)
    hit_count = Column(Integer, default=1)
    last_seen_at = Column(DateTime, default=datetime.utcnow)
    created_at = Column(DateTime, default=datetime.utcnow)


class Order(Base):
    """A single order captured from a Facebook Messenger customer.

    S8.C6: fully self-describing. Customer name / phone / address + Meta PSID
    are snapshotted onto the row at creation time; there is no CustomerProfile
    lookup and no Cart. status: draft → pending → confirmed / rejected / cancelled.
    Line items live in OrderItem rows."""
    __tablename__ = "orders"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     index=True, nullable=False)
    psid = Column(Text, index=True, nullable=False)          # Meta PSID — how we message the customer back
    customer_name = Column(Text, nullable=True)
    customer_phone = Column(Text, nullable=True)
    customer_address = Column(Text, nullable=True)
    total_price = Column(Numeric, nullable=False)
    delivery_zone = Column(Text, nullable=True)              # "inside" | "outside"
    delivery_charge = Column(Numeric, nullable=True)
    transaction_id = Column(Text, nullable=True)
    # S8.M10 payment metadata snapshotted from the customer's form reply.
    payer_phone = Column(Text, nullable=True)                # customer's bKash/Rocket number
    payment_method = Column(Text, nullable=True)             # matched against BusinessProfile at admin-review time
    # status: draft | pending | awaiting_admin_review | confirmed | rejected | cancelled
    status = Column(Text, default="draft")
    # S8.M11 page-owner decision (page_id already on the row identifies who acted)
    admin_note = Column(Text, nullable=True)                 # rejection reason (required on reject) — kept name for schema stability
    reviewed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    items = relationship("OrderItem", back_populates="order")

    # S8.M1 — idempotent order creation. Two identical form replies from
    # the same customer with the same transaction id must resolve to one
    # order, not two. Nullable transaction_id rows (draft, non-form path)
    # don't participate in the constraint (Postgres treats NULLs as
    # distinct by default), so this only guards the S8.M10 form path.
    __table_args__ = (
        UniqueConstraint(
            "page_id", "psid", "transaction_id",
            name="uq_orders_page_psid_txn",
        ),
    )


class OrderItem(Base):
    """One line item in an Order (snapshot of a CartItem at checkout time)."""
    __tablename__ = "order_items"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    order_id = Column(UUID(as_uuid=True), ForeignKey("orders.id"), index=True, nullable=False)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.id"), nullable=True)
    product_name = Column(Text, nullable=False)      # snapshot
    price = Column(Numeric, nullable=False)          # snapshot
    quantity = Column(Integer, default=1, nullable=False)

    order = relationship("Order", back_populates="items")


class UploadJob(Base):
    """One row per CSV upload. Scoped to a Page."""
    __tablename__ = "upload_jobs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=False, index=True)
    status = Column(String, default="pending")          # pending/processing/done/failed
    total = Column(Integer, default=0)
    processed = Column(Integer, default=0)
    failed = Column(Integer, default=0)                 # rows sent to failed_products
    error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    page = relationship("Page")


class FailedProduct(Base):
    """Admin-only log of products that failed enrichment or embedding after admin approval.
    Page owners never see this table — they see submission_status='processing_failed' on their upload row."""
    __tablename__ = "failed_products"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=False, index=True)
    upload_id = Column(UUID(as_uuid=True), ForeignKey("product_uploads.id", ondelete="SET NULL"),
                       nullable=True, index=True)  # Link to source ProductUpload (SET NULL so deleting upload doesn't cascade)
    upload_job_id = Column(UUID(as_uuid=True), ForeignKey("job_trackers.id", ondelete="SET NULL"),
                           nullable=True, index=True)  # Which job failed it

    product_name = Column(Text, nullable=True)
    category = Column(Text, nullable=True)
    raw_row = Column(JSONB, default=dict)    # the merchant's original CSV row, verbatim

    # Error classification
    stage = Column(String, nullable=False, index=True)    # validation | enrichment | embedding | storage
    reason = Column(Text, nullable=False)                  # human-readable explanation
    error_type = Column(String, default="transient", index=True)  # transient | permanent | system
    error_details = Column(JSONB, nullable=True)  # {traceback, response_status, error_code, ...}
    llm_model_attempted = Column(String, nullable=True)

    # Retry tracking
    retry_count = Column(Integer, default=0)  # How many times we've retried
    can_retry = Column(Boolean, default=True)  # False if permanent error
    last_retry_at = Column(DateTime, nullable=True)  # When we last attempted to retry

    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    soft_deleted_at = Column(DateTime, nullable=True)  # Soft-delete for old records


class ProductUpload(Base):
    """Staging table for product submissions awaiting admin review.

    Workflow: draft → submitted_for_review → under_review → approved | rejected
    On approved: enrichment runs → row DELETED (product lands in products table)
    On enrichment failure: submission_status = processing_failed (row stays, page owner notified)
    """
    __tablename__ = "product_uploads"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=False, index=True)

    # Raw product data (sparse input from page owner)
    product_name = Column(Text, nullable=False, index=True)
    category = Column(Text, nullable=True)
    description = Column(Text, nullable=True)
    price = Column(Numeric, nullable=True)
    discount_price = Column(Numeric, nullable=True)
    stock = Column(Integer, nullable=True)
    post_link = Column(Text, nullable=False)
    attributes = Column(JSONB, default=dict)

    # Validation status
    validation_errors = Column(JSONB, default=list)  # [{field, error}]
    is_valid = Column(Boolean, default=False, index=True)

    # Submission workflow
    # draft → submitted_for_review → under_review → (approved | rejected | processing_failed)
    # approved rows are DELETED after successful enrichment — they never stay as "live"
    submission_status = Column(String, default="draft", index=True)
    rejection_reason = Column(Text, nullable=True)  # set by admin on rejection
    rejected_at = Column(DateTime, nullable=True)
    soft_deleted_at = Column(DateTime, nullable=True)

    # Admin approval
    approval_status = Column(String, default="pending", index=True)  # pending | approved | rejected
    admin_id = Column(UUID(as_uuid=True), ForeignKey("admins.id"), nullable=True)
    approved_at = Column(DateTime, nullable=True)

    # Enrichment tracking (after approval)
    enrichment_status = Column(String, default="pending", index=True)  # pending | processing | done | failed

    # Cost tracking: ESTIMATED (at submission time, shown to admin before approval)
    estimated_tokens = Column(Integer, nullable=True)
    estimated_cost_usd = Column(Numeric(12, 6), nullable=True, default=0)
    estimated_cost_bdt = Column(Numeric(12, 4), nullable=True, default=0)

    # Cost tracking: ACTUAL (captured from API responses, written before row is deleted on success)
    actual_tokens_input = Column(Integer, nullable=True, default=0)
    actual_tokens_output = Column(Integer, nullable=True, default=0)
    actual_cost_usd = Column(Numeric(12, 6), nullable=True, default=0)
    actual_cost_bdt = Column(Numeric(12, 4), nullable=True, default=0)

    # Tracking
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class JobTracker(Base):
    """Tracks bulk submission/approval jobs for real-time progress tracking via SSE.

    Job types:
    - page_submit: page owner submitting products for admin review
    - admin_approve: admin approving products for enrichment + embedding

    Status: pending → processing → completed (failed is also terminal)
    """
    __tablename__ = "job_trackers"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    job_type = Column(String, nullable=False, index=True)  # page_submit | admin_approve
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=False, index=True)
    admin_id = Column(UUID(as_uuid=True), ForeignKey("admins.id", ondelete="SET NULL"),
                      nullable=True, index=True)

    status = Column(String, default="pending", nullable=False, index=True)  # pending | processing | completed | failed
    total_items = Column(Integer, nullable=False)
    processed_items = Column(Integer, default=0, nullable=False)
    failed_items = Column(Integer, default=0, nullable=False)

    # Progress tracking per item: [{"upload_id": "...", "product_name": "...", "status": "pending|processing|completed|failed", "message": "..."}]
    items_progress = Column(JSONB, default=list, nullable=False)

    # Error details if job failed
    error_message = Column(Text, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    completed_at = Column(DateTime, nullable=True)
    soft_deleted_at = Column(DateTime, nullable=True)  # Soft-delete for old jobs


class WebhookEvent(Base):
    """Track webhook events for debugging and monitoring."""
    __tablename__ = "webhook_events"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(String, nullable=False, index=True)  # Meta page_id
    event_type = Column(String, nullable=False)  # message | postback | delivery | read | etc
    sender_psid = Column(String, nullable=True)  # Customer PSID
    message_text = Column(Text, nullable=True)
    status = Column(String, nullable=False)  # received | processing | processed | failed
    error_message = Column(Text, nullable=True)
    error_details = Column(JSONB, nullable=True)

    # Signature validation
    signature_valid = Column(Boolean, nullable=True)

    # Response tracking
    response_sent = Column(Boolean, default=False)
    response_text = Column(Text, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    processed_at = Column(DateTime, nullable=True)
