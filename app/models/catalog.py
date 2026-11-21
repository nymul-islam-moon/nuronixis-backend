"""catalog tables."""
import uuid
from sqlalchemy import Column, Integer, Boolean, String, DateTime, ForeignKey, Text, Numeric, UniqueConstraint, Enum as SAEnum, Index, text as sa_text
from sqlalchemy.dialects.postgresql import UUID, JSONB, ARRAY
from sqlalchemy.orm import relationship
from datetime import datetime
from pgvector.sqlalchemy import Vector
from app.core.database import Base


# text-embedding-3-small — used for every product vector and every query
# vector in the adaptive multi-vector pipeline. 1536 dims, ~$0.02 per 1M
# tokens, HNSW index ~half the size of the old -large (3072) setup.
EMBEDDING_DIM = 1536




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
    # Variants: one row per sellable variant. product_name is the display name
    # ("Miniket Rice (1kg)"), base_name the shared product name ("Miniket Rice"),
    # group_key the normalised base_name that ties the variants together, and
    # variant_attrs the values the owner typed ({"size": "1kg"}). A plain product
    # is a group of one: variant_attrs empty, group_key = its own name.
    base_name = Column(Text, nullable=True)
    group_key = Column(Text, nullable=True, index=True)
    variant_attrs = Column(JSONB, nullable=False, default=dict, server_default="{}")
    # the option's number inside its product, never reused: product P101's options are P1011, P1012, ...
    option_no = Column(Integer, nullable=True)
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


class AttributeType(Base):
    """An attribute name the admin offers to every shop (Size, Colour, Fabric...).
    The values are typed by each shop owner per variant; only the names live here."""
    __tablename__ = "attribute_types"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    key = Column(String(40), nullable=False, unique=True, index=True)       # slug used in variant_attrs and CSV headers
    name = Column(String(60), nullable=False)                               # shown in the panels
    sort_order = Column(Integer, nullable=False, default=0, server_default="0")
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ProductCode(Base):
    """The short number a customer types for one product group of a Page. Allocated once,
    never reused (rows stay when the products are deleted), and goes with the Page."""
    __tablename__ = "product_codes"
    __table_args__ = (
        UniqueConstraint("page_id", "group_key", name="uq_product_codes_page_group"),
        UniqueConstraint("page_id", "code", name="uq_product_codes_page_code"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"), nullable=False, index=True)
    group_key = Column(Text, nullable=False)
    code = Column(Integer, nullable=False)
    last_option = Column(Integer, nullable=False, default=0, server_default="0")   # the last option number given
    created_at = Column(DateTime, default=datetime.utcnow)
