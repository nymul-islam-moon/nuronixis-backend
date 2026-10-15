import uuid
from sqlalchemy import Column, Integer, Boolean, String, DateTime, ForeignKey, Text, Numeric, UniqueConstraint, Enum as SAEnum, Index, text as sa_text
from sqlalchemy.dialects.postgresql import UUID, JSONB, ARRAY
from sqlalchemy.orm import relationship
from datetime import datetime
from pgvector.sqlalchemy import Vector
from app.core.database import Base
from app.core.secret_box import EncryptedText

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

    # True only when the ADMIN explicitly turned llm_enabled off via the
    # manual toggle (page_service.toggle_llm) — distinct from llm_enabled
    # being False for any other reason (never assigned yet, subscription
    # lapsed). Assign-subscription and top-up-revive both auto-turn
    # llm_enabled back on as part of "make this page live" — this flag lets
    # them skip that auto-enable when the admin deliberately switched it
    # off, so a manual off-switch sticks until the admin flips it back on
    # themselves. Cleared whenever llm_enabled is turned back on for any
    # reason.
    llm_manually_disabled = Column(Boolean, default=False, nullable=False)

    # When true, every inbound customer message + outbound bot reply on this
    # page is appended to backend/logs/{page_username}/{psid}/conversation.log
    # for debugging / auditing. Off by default; admin flips it per page.
    conversation_log_enabled = Column(Boolean, default=False, nullable=False, index=True)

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
    show_on_home = Column(Boolean, default=True, nullable=False)  # listed publicly (home page, owner plan list)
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



class Product(Base):
    """A product row belongs to a single Facebook Page (each Page is a shop
    with its own catalog). One merchant Customer may own several Pages, and
    each Page has its own distinct product list — the same product_name can
    exist on two pages of the same customer without conflict."""
    __tablename__ = "products"
    __table_args__ = (
        UniqueConstraint("page_id", "product_name", name="uq_products_page_product_name"),
        # Phase 4 (multi-vertical) — one generic GIN index over the entire
        # enriched_metadata.attributes JSONB. Supports the ?| / ?& / @> /
        # ->> operators used by find_by_attributes across ALL vertical schemas
        # (grocery, electronics, medicine, clothing, etc.). Replaces the four
        # per-key grocery-specific indexes that only worked for one vertical.
        Index(
            "ix_products_attributes_gin",
            sa_text("(enriched_metadata->'attributes')"),
            postgresql_using="gin",
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=False, index=True)
    product_name = Column(Text)
    category = Column(Text, index=True)
    price = Column(Numeric)
    discount_price = Column(Numeric, nullable=True)
    # Every product holds a quantity (0 = stock out → backorder decides).
    stock = Column(Integer, nullable=False, default=0, server_default="0")
    description = Column(Text)
    post_link = Column(Text)                             # social media post link (mandatory)
    # Structured LLM enrichment (synonyms/translations/keywords/etc.) —
    # the JSON produced by app.services.adaptive.normalizer.
    enriched_metadata = Column(JSONB, default=dict)

    # Adaptive multi-vector pipeline
    # tier: thin | normal | heavy — set by the row classifier before normalization
    normalization_tier = Column(
        SAEnum("thin", "normal", "heavy", name="normalization_tier_enum"),
        nullable=True, index=True,
    )
    # status: ok | partial | failed — partial = product saved but with warnings;
    # failed products land in FailedProduct instead
    normalization_status = Column(
        SAEnum("ok", "partial", "failed", name="normalization_status_enum"),
        nullable=True, index=True,
    )

    # Per-tier text inputs to the three embedding vectors — stored so we can
    # reprocess without re-running normalization
    identity_text = Column(Text, nullable=True)
    semantic_text = Column(Text, nullable=True)
    full_text = Column(Text, nullable=True)

    vec_identity = Column(Vector(EMBEDDING_DIM), nullable=True)
    vec_semantic = Column(Vector(EMBEDDING_DIM), nullable=True)
    vec_full = Column(Vector(EMBEDDING_DIM), nullable=True)

    # Type identity tags — specific terms naming what this product IS (English + Bengali + Banglish).
    # GIN-indexed for fast &&-overlap (Layer 0 search). Separate from semantic_text which is
    # too generic (all food items share "beverage", "flavor", etc.).
    product_type_synonyms = Column(ARRAY(Text), nullable=True)

    # Phase 2 (multi-vertical) — the single business_type this product belongs
    # to, chosen from the page's BusinessProfile.business_types at enrichment
    # time. Drives per-product attribute schema selection and enables the
    # search cascade to soft-boost same-vertical matches for vertical-specific
    # queries. Null on legacy rows enriched before this feature; the search
    # path treats null as "no vertical preference".
    resolved_vertical = Column(Text, nullable=True, index=True)

    # Model version tracking for audit trail and compatibility
    llm_model_used = Column(String, nullable=True)      # e.g., "gpt-4o-mini", set during normalize+enrich
    embedding_model_used = Column(String, nullable=True)  # e.g., "text-embedding-3-small", set during embedding

    # Optimistic locking for concurrent stock updates (replaces pessimistic locking)
    version = Column(Integer, default=0)                # incremented on each update

    # Cost tracking (LLM enrichment + embeddings) — admin-only visibility
    cost_usd = Column(Numeric(12, 6), nullable=True, default=0)  # LLM + embedding cost in USD
    cost_bdt = Column(Numeric(12, 4), nullable=True, default=0)  # LLM + embedding cost in BDT

    # C3 — running count of confirmed sales. Incremented (+quantity) by the
    # page admin's order-approve action; drives top-selling sort in the search
    # cascade. Persistent (no rolling window).
    sold_count = Column(Integer, nullable=False, default=0, server_default="0", index=True)

    # Owner's selling switch. "hold" hides the product from the bot entirely
    # (search, name / post-link lookup, catalog, cart) whatever its stock or
    # the backorder setting; it keeps its slot and enrichment so "continue"
    # costs nothing. Out-of-stock is NOT a state: stock == 0 plus the page's
    # backorder flag decides between "stock out" and preorder.
    sale_status = Column(
        SAEnum("continue", "hold", name="product_sale_status_enum"),
        default="continue", nullable=False, server_default="continue", index=True,
    )

    # Review workflow — replaces the product_uploads staging table
    # pending: just uploaded, awaiting page-owner review submission
    # submitted: page owner sent for admin review
    # processing: admin approved, ARQ enrichment running
    # live: enrichment done, searchable by customers
    # rejected: admin decision — page owner must fix and resubmit
    # failed: enrichment system failure — admin can retry
    review_status = Column(
        SAEnum("pending", "submitted", "processing", "live", "rejected", "failed",
               name="review_status_enum"),
        default="pending",
        nullable=False,
        index=True,
    )
    rejection_reason = Column(Text, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class SeedPhrase(Base):
    """Table 1 — static, hardcoded, seeded at startup (see app.intent.seed_static_phrases).
    Fast pg_trgm fuzzy match for common greetings/bot-probes, checked BEFORE
    IntentCache (Table 2) so these — and their typo/near-typo variants — never
    need an embedding or LLM call. Only covers "greeting"/"identity_probe";
    business_info/product_search always require real classification."""
    __tablename__ = "seed_phrases"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    phrase = Column(Text, unique=True, index=True)       # canonical normalized (lowercase, stripped) phrase
    intent = Column(Text)                                # "greeting" | "identity_probe"
    reply = Column(Text)                                 # ready-made reply (generic opener for greeting)
    created_at = Column(DateTime, default=datetime.utcnow)


class IntentCache(Base):
    """Global (not per-customer) cache of classified non-product-search intents —
    greetings/business-info/identity-probe small talk are language patterns,
    not business-specific. product_search is never cached here (see
    app/intent.py)."""
    __tablename__ = "intent_cache"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    query_text = Column(Text, unique=True, index=True)  # normalized text; also the dedup key —
                                                          # see classify_intent()'s IntegrityError handling
    query_embedding = Column(Vector(EMBEDDING_DIM))
    intent = Column(Text)                                # greeting|business_info|identity_probe|product_search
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
    last_search_results = Column(JSONB, nullable=True)  # products shown in the most recent resolved
                                                          # product_search reply (found/similar/choose),
                                                          # used by app.intent.try_resolve_followup() to
                                                          # answer "cheap"/"expensive"/"this one" follow-ups
                                                          # without re-classifying or re-searching
    # B1 — short rolling turn history for the query rewriter. List of
    # {"role":"user"|"bot", "text": <=400 chars, "ts": ISO8601}. Capped at
    # the last 5 turns on append. NULL for legacy rows — rewriter treats
    # NULL / empty as "no history to resolve against" and skips.
    recent_turns = Column(JSONB, default=list, nullable=True)
    phase = Column(
        SAEnum("discovery", "product_search", "checkout", name="conversation_phase_enum"),
        default="discovery",
    )            # "discovery"|"product_search"|"checkout" —
                                                          # drives the checkout-lock in messenger.py
    # Gap 12 — stores soft session preferences that carry across turns.
    # Currently used for {"budget": {"min_price": <float|null>, "max_price": <float|null>}}
    # Written after a product_search that included a price filter; cleared when
    # the customer mentions a new budget or starts a fresh query with no price.
    session_context = Column(JSONB, nullable=True)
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


class OrderGroup(Base):
    """Parent of a single customer's checkout event. Owns the identity fields
    (customer / address / payment / totals / order_code) that are shared by
    every fulfillment section beneath it. A group has at most two Order
    sections underneath: `normal` (in-stock items) and `preorder` (backordered
    items). The 11-digit order_code exposed to the customer belongs to the
    group, not to any single section — so when a customer quotes their code
    we always land on the whole purchase and can then show the two sections.

    Introduced by the order-groups refactor. During the transition the
    parallel columns on `orders` remain populated as a compat shim; they are
    dropped in a later step once every read path has migrated to the group.
    """
    __tablename__ = "order_groups"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     index=True, nullable=False)
    # 11-digit Luhn code — this is THE customer-facing identifier.
    order_code = Column(String(11), unique=True, index=True, nullable=True)
    psid = Column(Text, index=True, nullable=False)
    # Shared identity — snapshot from the checkout form.
    customer_name = Column(Text, nullable=True)
    customer_phone = Column(Text, nullable=True)
    district = Column(Text, nullable=True)
    upazila = Column(Text, nullable=True)
    union_area = Column(Text, nullable=True)
    post_code = Column(String(4), nullable=True)
    street_address = Column(Text, nullable=True)
    landmark = Column(Text, nullable=True)
    # Roll-ups across all sections. Kept as columns (not derived) so read
    # paths can filter/sort on totals without a join+aggregate.
    subtotal = Column(Numeric, nullable=True)
    delivery_zone = Column(Text, nullable=True)              # "inside" | "outside"
    delivery_charge = Column(Numeric, nullable=True)
    total_price = Column(Numeric, nullable=True)
    # Payment snapshot. Group-level because a single payment covers the
    # whole checkout — clearing this (Wrong Payment) reverts every section
    # to awaiting_payment_correction together.
    transaction_id = Column(Text, nullable=True)
    payment_phone = Column(Text, nullable=True)
    payment_method = Column(Text, nullable=True)
    # 24h TTL from creation. The hourly cleanup loop deletes groups past
    # cleanup_at; sections cascade via FK.
    cleanup_at = Column(DateTime, nullable=True, index=True)
    # Timestamp of when this group's Normal section was approved. Set by
    # the approve endpoint before the section row is deleted. Used by
    # the preorder auto-promotion job to distinguish "Normal was
    # approved earlier" (leave preorder as its own section, just flip
    # status to awaiting_admin_review when stock arrives) from "Normal
    # never existed" (100% preorder cart — create a fresh Normal
    # section under the group and merge qualifying preorder lines into
    # it). Null until the first Normal approval.
    normal_confirmed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    sections = relationship(
        "Order",
        back_populates="group",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    # One group per checkout event: (page_id, psid, transaction_id) is the
    # natural key. Idempotency for the S8.M1 race moves here from `orders`.
    __table_args__ = (
        UniqueConstraint(
            "page_id", "psid", "transaction_id",
            name="uq_order_groups_page_psid_txn",
        ),
    )


class Order(Base):
    """A single fulfillment section within an OrderGroup.

    Post-refactor: an Order is a `normal` or `preorder` section of a parent
    OrderGroup — customer/address/payment/totals live on the group. The row
    carries only what varies per section (status, admin note, review
    timestamp) plus the group_id link. Line items live in OrderItem rows
    and point at the section.

    Transition state: during the dual-write phase, the group_id / section
    columns are added alongside the legacy customer/payment/etc columns.
    Once every path has migrated, the legacy columns are dropped.
    """
    __tablename__ = "orders"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     index=True, nullable=False)
    # Parent OrderGroup — identity, address, payment, and totals all live
    # on the group. Every section belongs to exactly one group.
    group_id = Column(
        UUID(as_uuid=True),
        ForeignKey("order_groups.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    # `normal` = in-stock items, ships now.
    # `preorder` = backordered items, waits for stock.
    section = Column(
        SAEnum("normal", "preorder", name="order_section_enum"),
        nullable=False,
    )
    # Per-section totals — sum of items in this section (+ delivery on
    # the normal section when both sections exist; on the preorder
    # section when the cart is 100% preorder).
    total_price = Column(Numeric, nullable=False)
    delivery_charge = Column(Numeric, nullable=True)
    # Workflow status of this section:
    #   awaiting_admin_review     — waiting for owner approval
    #   awaiting_payment_correction — owner clicked "Wrong Payment"
    #   preorder                  — preorder section waiting for stock
    #   confirmed                 — approved (section is deleted right after)
    status = Column(
        SAEnum("awaiting_admin_review", "awaiting_payment_correction",
               "preorder", "confirmed",
               name="order_status_enum"),
        default="awaiting_admin_review",
    )
    admin_note = Column(Text, nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    items = relationship(
        "OrderItem",
        back_populates="order",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    group = relationship("OrderGroup", back_populates="sections")

    # At most one section of each kind per group.
    __table_args__ = (
        UniqueConstraint("group_id", "section", name="uq_orders_group_id_section"),
    )


class OrderItem(Base):
    """One line item in an Order (snapshot of a CartItem at checkout time)."""
    __tablename__ = "order_items"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    order_id = Column(UUID(as_uuid=True), ForeignKey("orders.id", ondelete="CASCADE"),
                      index=True, nullable=False)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.id"), nullable=True)
    product_name = Column(Text, nullable=False)      # snapshot
    price = Column(Numeric, nullable=False)          # snapshot
    quantity = Column(Integer, default=1, nullable=False)

    order = relationship("Order", back_populates="items")


class CustomerCheckoutInfo(Base):
    """Saved checkout details per (page, psid). Written on order approval,
    read on Place Order / checkout_intent to pre-fill the payment form so
    returning customers don't retype name/phone/address/payer phone.

    One row per (page, psid) — always reflects the customer's most recent
    APPROVED order. Rejected/pending orders never populate this table."""
    __tablename__ = "customer_checkout_info"
    __table_args__ = (
        UniqueConstraint("page_id", "psid", name="uq_customer_checkout_info_page_psid"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=False, index=True)
    psid = Column(Text, nullable=False, index=True)
    # Audit link back to the Order that created this row. FK sets NULL when
    # that Order is 24h-purged so the customer identity survives.
    order_id = Column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    customer_name = Column(Text, nullable=False)
    contact_phone = Column(Text, nullable=False)          # 11 digits (D2) — delivery callback
    # Structured BD address — mirrors Order fields; nullable individually
    # because the enabled/required set is driven per-page.
    district = Column(Text, nullable=True)
    upazila = Column(Text, nullable=True)
    union_area = Column(Text, nullable=True)
    post_code = Column(String(4), nullable=True)
    street_address = Column(Text, nullable=True)
    landmark = Column(Text, nullable=True)
    payment_phone = Column(Text, nullable=False)    # 11 digits (D2) — bKash / Nagad
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class UploadJob(Base):
    """One row per CSV upload. Scoped to a Page."""
    __tablename__ = "upload_jobs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=False, index=True)
    status = Column(
        SAEnum("pending", "processing", "done", "failed",
               name="upload_job_status_enum"),
        default="pending",
    )          # pending/processing/done/failed
    total = Column(Integer, default=0)
    processed = Column(Integer, default=0)
    failed = Column(Integer, default=0)                 # rows sent to failed_products
    error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    page = relationship("Page")


class FailedProduct(Base):
    """Admin-only log of products that failed enrichment or embedding after admin approval.
    Page owners see the product as review_status='failed' when enrichment fails."""
    __tablename__ = "failed_products"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=False, index=True)
    upload_id = Column(UUID(as_uuid=True), nullable=True, index=True)  # product_id reference (no FK — table-free)
    upload_job_id = Column(UUID(as_uuid=True), ForeignKey("job_trackers.id", ondelete="SET NULL"),
                           nullable=True, index=True)  # Which job failed it

    product_name = Column(Text, nullable=True)
    category = Column(Text, nullable=True)
    raw_row = Column(JSONB, default=dict)    # the merchant's original CSV row, verbatim

    # Error classification
    stage = Column(
        SAEnum("validation", "enrichment", "embedding", "storage",
               name="failed_product_stage_enum"),
        nullable=False, index=True,
    )    # validation | enrichment | embedding | storage
    reason = Column(Text, nullable=False)                  # human-readable explanation
    error_type = Column(
        SAEnum("transient", "permanent", "system",
               name="failed_product_error_type_enum"),
        default="transient", index=True,
    )  # transient | permanent | system
    error_details = Column(JSONB, nullable=True)  # {traceback, response_status, error_code, ...}
    llm_model_attempted = Column(String, nullable=True)

    # Retry tracking
    retry_count = Column(Integer, default=0)  # How many times we've retried
    can_retry = Column(Boolean, default=True)  # False if permanent error
    last_retry_at = Column(DateTime, nullable=True)  # When we last attempted to retry

    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    soft_deleted_at = Column(DateTime, nullable=True)  # Soft-delete for old records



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

    status = Column(
        SAEnum("pending", "processing", "completed", "failed",
               name="job_tracker_status_enum"),
        default="pending", nullable=False, index=True,
    )  # pending | processing | completed | failed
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
    status = Column(
        SAEnum("received", "processing", "processed", "failed",
               name="webhook_event_status_enum"),
        nullable=False,
    )  # received | processing | processed | failed
    error_message = Column(Text, nullable=True)
    error_details = Column(JSONB, nullable=True)

    # Signature validation
    signature_valid = Column(Boolean, nullable=True)

    # Response tracking
    response_sent = Column(Boolean, default=False)
    response_text = Column(Text, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    processed_at = Column(DateTime, nullable=True)


class StockRequest(Base):
    """One row per (page, product) tracking customers waiting for a
    currently out-of-stock item. `waiting_psids` is a deduped list appended
    to on every fresh ask; the row is resolved (and all PSIDs notified) when
    the owner flips availability_state → in_stock or → discontinued.

    Retention: `pending` rows persist until owner action. `resolved` rows are
    trimmed to the 7 most recent per page (older auto-purged on new insert).
    """
    __tablename__ = "stock_requests"
    __table_args__ = (
        UniqueConstraint("page_id", "product_id", name="uq_stock_requests_page_product"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=False, index=True)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.id", ondelete="CASCADE"),
                        nullable=False, index=True)
    # Deduped list of PSIDs of customers who have asked for this product
    # while it was unavailable. Notified on resolve.
    waiting_psids = Column(JSONB, default=list, nullable=False)
    status = Column(
        SAEnum("pending", "resolved", name="stock_request_status_enum"),
        default="pending", nullable=False, server_default="pending", index=True,
    )
    first_asked_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_asked_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    resolved_at = Column(DateTime, nullable=True)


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
    """Read-only access token for the System Monitor API (/api/ops/*).
    Only the SHA-256 of the token is stored; the token itself is shown once."""
    __tablename__ = "ops_tokens"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(100), nullable=False)
    token_hash = Column(String(64), unique=True, index=True, nullable=False)
    token_prefix = Column(String(16), nullable=False)
    # N64 — what the token is for: "system" (System Monitor API on its own) or
    # "messages" (page messages, only together with a conversation grant).
    scope = Column(String(16), nullable=False, default="system")
    ttl_hours = Column(Integer, nullable=False, default=24)     # chosen lifetime, kept on regenerate
    expires_at = Column(DateTime, nullable=False)
    revoked_at = Column(DateTime, nullable=True)
    last_used_at = Column(DateTime, nullable=True)
    last_used_ip = Column(String(64), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class OpsAccessLog(Base):
    """Audit trail: every /api/ops/* call made with an access token."""
    __tablename__ = "ops_access_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    token_id = Column(UUID(as_uuid=True), ForeignKey("ops_tokens.id", ondelete="CASCADE"),
                      nullable=False, index=True)
    path = Column(String(300), nullable=False)
    ip = Column(String(64), nullable=True)
    grant_id = Column(UUID(as_uuid=True), nullable=True)   # N64 — the conversation grant used, if any
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)


class OpsConversationGrant(Base):
    """N64 — the second token: which conversations a messages token may read.
    A conversation is one customer message + the bot's reply, identified by
    Meta's message id. Only the SHA-256 of the token is stored."""
    __tablename__ = "ops_conversation_grants"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    label = Column(String(100), nullable=True)
    token_hash = Column(String(64), unique=True, index=True, nullable=False)
    token_prefix = Column(String(16), nullable=False)
    conversations = Column(JSONB, nullable=False, default=list)   # [{page_id, psid, mid}]
    # N65: the grant belongs to ONE messages token and lives exactly as long as it does
    token_id = Column(UUID(as_uuid=True), index=True, nullable=True)
    expires_at = Column(DateTime, nullable=True)    # unused since N65 — the token holds the time
    revoked_at = Column(DateTime, nullable=True)
    last_used_at = Column(DateTime, nullable=True)
    last_used_ip = Column(String(64), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


# ── N68 Security: brute-force protection ──────────────────────────────────

class SecurityBlockedIp(Base):
    """An IP that may not use the site or API at all. Auto-added after too many
    failed logins (permanent until an admin unblocks it) or blocked by hand."""
    __tablename__ = "security_blocked_ips"

    ip = Column(String(64), primary_key=True)
    reason = Column(String(200), nullable=False)
    source = Column(String(16), nullable=False, default="auto")   # auto | admin
    failed_attempts = Column(Integer, nullable=False, default=0)
    country = Column(String(8), nullable=True)
    last_path = Column(String(200), nullable=True)
    user_agent = Column(String(300), nullable=True)
    last_username = Column(String(200), nullable=True)
    note = Column(String(300), nullable=True)
    blocked_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class SecurityAllowedIp(Base):
    """A trusted IP (e.g. the admin's office): never blocked, never account-locked."""
    __tablename__ = "security_allowed_ips"

    ip = Column(String(64), primary_key=True)
    note = Column(String(300), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class SecurityEvent(Base):
    """Security log: failed logins, blocks, unblocks, allowlist changes. Kept 30 days."""
    __tablename__ = "security_events"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    kind = Column(String(32), nullable=False, index=True)
    ip = Column(String(64), nullable=True, index=True)
    country = Column(String(8), nullable=True)
    username = Column(String(200), nullable=True)
    path = Column(String(200), nullable=True)
    detail = Column(String(300), nullable=True)
