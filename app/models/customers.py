"""customers tables."""
import uuid
from sqlalchemy import Column, Integer, Boolean, String, DateTime, ForeignKey, Text, Numeric, UniqueConstraint, Enum as SAEnum
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship
from datetime import datetime
from app.core.database import Base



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
    last_search_results = Column(JSONB, nullable=True)  # products shown in the most recent reply; the AI
                                                          # engine reads them as context ("this one", "show again")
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


class FlaggedCustomer(Base):
    """A customer the Page owner marked as a fake-order creator. While `ends_at`
    is in the future the bot does not answer that Messenger ID on this Page, and
    an order form that uses one of the stored phone numbers creates no order.

    Per Page only — never shared with another Page. Phone numbers are stored as
    keyed hashes (matching only); the last four digits are kept for display.
    Deleted when the days end, when the owner unflags, and with the Page."""
    __tablename__ = "flagged_customers"
    __table_args__ = (
        UniqueConstraint("page_id", "psid", name="uq_flagged_customers_page_psid"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(UUID(as_uuid=True), ForeignKey("pages.id", ondelete="CASCADE"),
                     nullable=False, index=True)
    psid = Column(Text, nullable=False, index=True)
    customer_name = Column(Text, nullable=True)
    phone_hash = Column(Text, nullable=True, index=True)
    payer_phone_hash = Column(Text, nullable=True, index=True)
    phone_last4 = Column(String(4), nullable=True)
    address = Column(Text, nullable=True)
    note = Column(Text, nullable=True)
    flagged_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    ends_at = Column(DateTime, nullable=False, index=True)
    blocked_attempts = Column(Integer, default=0, nullable=False)
    last_blocked_at = Column(DateTime, nullable=True)
    source = Column(String(10), default="owner", nullable=False)   # "owner" (flagged by hand) | "auto" (5 pointless messages)
    last_notice_at = Column(DateTime, nullable=True)               # last static "our team will check" message sent
    # source "handoff": the customer waits for an expert; `note` holds the reason, these the last thing they wrote.
    last_message = Column(Text, nullable=True)
    last_message_at = Column(DateTime, nullable=True)


class WebhookEvent(Base):
    """Track webhook events for debugging and monitoring."""
    __tablename__ = "webhook_events"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    page_id = Column(String, nullable=False, index=True)  # Meta page_id
    event_type = Column(String, nullable=False)  # message | postback | delivery | read | etc
    sender_psid = Column(String, nullable=True)  # Customer PSID
    # No message or reply text is stored here: only who, what kind, status and timing.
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

    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    processed_at = Column(DateTime, nullable=True)
