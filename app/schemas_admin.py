"""Admin-side Pydantic schemas for the three SKU catalogs:
server access tiers, product packs, message packs.

See blueprint section 6 (SKU Catalog) for pricing spec.
"""
import uuid
from datetime import datetime
from typing import Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from app.constants import PaymentMethod


def _clean(v: str) -> str:
    if not v or not v.strip():
        raise ValueError("must not be empty")
    return v.strip()


# ── BundlePack (S6.M6, unified subscription SKU per Appendix F) ───────────

class BundlePackCreate(BaseModel):
    """Code is auto-generated from name by the service (slugified, unique).
    All numeric fields are BDT integers or plain counts (no cents).
    msg_per_skipped_product is auto-computed by the service; do not send it."""
    name: str
    price_bdt: int = Field(ge=0)
    duration_days: int = Field(gt=0)
    base_messages: int = Field(ge=0)
    max_products: int = Field(ge=0)
    is_active: bool = True
    show_on_home: bool = True
    sort_order: int = 0
    description: Optional[str] = None

    @field_validator("name")
    @classmethod
    def _v(cls, v): return _clean(v)


class BundlePackUpdate(BaseModel):
    name: Optional[str] = None
    price_bdt: Optional[int] = Field(default=None, ge=0)
    duration_days: Optional[int] = Field(default=None, gt=0)
    base_messages: Optional[int] = Field(default=None, ge=0)
    max_products: Optional[int] = Field(default=None, ge=0)
    is_active: Optional[bool] = None
    show_on_home: Optional[bool] = None
    sort_order: Optional[int] = None
    description: Optional[str] = None


class BundlePackOut(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    price_bdt: int
    duration_days: int
    base_messages: int
    max_products: int
    msg_per_skipped_product: int
    is_active: bool
    show_on_home: bool = True
    sort_order: int
    description: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    # Phase 3 (server/subscription capacity link) — live status computed
    # against the current server config + currently allocated pages. None
    # when the plan doesn't consume product capacity (messages-only) or the
    # server isn't configured yet; see server_capacity_service.capacity_for_plan.
    capacity_configured: bool = True
    capacity_activatable_now: Optional[int] = None
    capacity_blocked: bool = False
    capacity_message: Optional[str] = None

    # Combined worst-case cost/profit (plan_cost_service): message + product
    # enrichment + storage, checked against price_bdt.
    cost_configured: bool = False
    cost_message_bdt: Optional[float] = None
    cost_product_bdt: Optional[float] = None
    cost_storage_bdt: Optional[float] = None
    cost_total_bdt: Optional[float] = None
    cost_profit_bdt: Optional[float] = None
    cost_margin_pct: Optional[float] = None
    cost_verdict: Optional[str] = None
    cost_message: Optional[str] = None

    model_config = {"from_attributes": True}


# ── Page Accounts + Purchases ──────────────────────────────────────────────


class PageAccountOut(BaseModel):
    id: uuid.UUID
    page_id: uuid.UUID
    server_paid_until: Optional[datetime] = None
    product_slots_purchased: int
    product_slots_used: int
    product_slots_remaining: int
    messages_remaining: int
    messages_depleted_at: Optional[datetime] = None
    catalog_status: str
    # S6.M10 subscription lifecycle
    bundle_pack_code: Optional[str] = None
    bundle_pack_name: Optional[str] = None
    messages_total_granted: Optional[int] = None
    subscription_state: str = "inactive"
    selected_products: Optional[int] = None
    grace_started_at: Optional[datetime] = None
    grace_days_remaining: Optional[int] = None
    delete_button_enabled: bool = False
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class TopupRequest(BaseModel):
    """Mid-period top-up. Adds messages to the page's CURRENT period
    without moving its end date — `ends_at` is fixed at purchase and
    nothing extends it. Messages only, must be > 0 — product slots are
    never top-uppable (see topup_service module docstring)."""
    messages: int = Field(gt=0)
    note: Optional[str] = None


class TopupCostPreview(BaseModel):
    """Real, automated cost for a proposed top-up — same rate the
    BundlePack profit calculator uses (message_cost_service), so the admin
    never has to guess what to charge. Messages only — top-up never adds
    product slots (see topup_service module docstring)."""
    messages: int
    cost_per_message_bdt: float
    message_cost_bdt: float
    total_cost_bdt: float
    suggested_price_bdt: int  # total_cost rounded up at a fixed default margin


class DeletePermissionRequest(BaseModel):
    """Admin flips the owner's hard-delete button on for a single delete,
    then flips it back off."""
    enabled: bool


class SubscriptionAssignRequest(BaseModel):
    """S6.M10 — admin assigns a BundlePack to a page. `bundle_pack_code`
    matches the seed codes (trial / starter / growth / pro / ...).
    `selected_products` must fall in [0, pack.max_products]. Payment fields
    mirror PurchaseCreate; amount defaults to pack.price_bdt if omitted."""
    bundle_pack_code: str
    selected_products: int = Field(ge=0)
    payment_method: str = "cash"
    payment_ref: Optional[str] = None
    payment_note: Optional[str] = None
    amount_paid_bdt: Optional[int] = Field(default=None, ge=0)

    @field_validator("bundle_pack_code")
    @classmethod
    def _code(cls, v): return _clean(v)

    @field_validator("payment_method")
    @classmethod
    def _pay(cls, v):
        if v not in [m.value for m in PaymentMethod]:
            raise ValueError(f"payment_method must be one of {sorted(m.value for m in PaymentMethod)}")
        return v


class SubscriptionAssignResponse(BaseModel):
    """Return payload for POST /api/admin/pages/{id}/subscription."""
    page_account: PageAccountOut
    purchase_id: uuid.UUID
    messages_granted: int
    upload_slots_granted: int
    duration_days_granted: int
    server_paid_until: datetime


class PurchaseCreate(BaseModel):
    sku_type: str                    # bundle_pack (only supported type post-S6.C1)
    sku_ref_id: uuid.UUID            # id of the BundlePack row
    amount_paid_cents: int = Field(gt=0)
    payment_method: str
    payment_ref: Optional[str] = None
    payment_note: Optional[str] = None

    @field_validator("sku_type")
    @classmethod
    def _sku(cls, v):
        allowed = {"bundle_pack"}
        if v not in allowed:
            raise ValueError(f"sku_type must be one of {sorted(allowed)}")
        return v

    @field_validator("payment_method")
    @classmethod
    def _pay(cls, v):
        if v not in [m.value for m in PaymentMethod]:
            raise ValueError(f"payment_method must be one of {sorted(m.value for m in PaymentMethod)}")
        return v


class PurchaseOut(BaseModel):
    id: uuid.UUID
    page_id: uuid.UUID
    sku_type: str
    sku_ref_id: uuid.UUID
    amount_paid_cents: int
    payment_method: str
    payment_ref: Optional[str] = None
    payment_note: Optional[str] = None
    granted_product_slots: int
    granted_messages: int
    granted_server_days: int
    created_at: datetime

    model_config = {"from_attributes": True}


# ── Server Settings (subscription/server capacity redesign) ───────────────
# .env-driven (SERVER_NAME/SERVER_CORES/SERVER_SIZE_GB/SERVER_PRICE_BDT/
# SERVER_DURATION_DAYS — see app.core.settings) since the worker-room
# redesign: ARQ concurrency can only be set at process start, so there is
# no live "apply" step to build an editable form around. This is a
# read-only dashboard now — no ServerConfigIn / PUT endpoint.

class ServerConfigOut(BaseModel):
    configured: bool                    # server_fully_configured (storage/cost math ready)
    server_name: Optional[str] = None
    server_size_gb: Optional[float] = None
    server_price_bdt: Optional[int] = None
    server_duration_days: Optional[int] = None
    cost_per_gb_bdt: float = 0.0
    # Storage-only per-product cost (disk footprint x cost/GB). Kept
    # separate for transparency — see cost_per_product_bdt for the number
    # the profit calculator actually prices against.
    cost_per_product_storage_bdt: float = 0.0
    # Real worst-case LLM enrichment cost for one product (normalize +
    # 3 embeddings, bounded by the same field-length caps enforced at
    # product creation). Added on top of storage cost below — this was
    # previously missing entirely from the calculator.
    cost_per_product_llm_bdt: float = 0.0
    # Total = storage + LLM. This is what the BundlePack calculator uses.
    cost_per_product_bdt: float = 0.0
    total_product_capacity: int = 0
    allocated_product_slots: int = 0
    remaining_product_capacity: int = 0
    # Phase 2 — real worst-case per-message LLM cost (bounded pipeline).
    # Independent of server config (messages don't consume disk), always
    # populated so the BundlePack calculator has one real number, not a
    # hardcoded guess.
    cost_per_message_bdt: float = 0.0
    # Worker room (Phase 5) — server_configured (SERVER_CORES alone is
    # enough for this, independent of the storage/cost fields above, which
    # need all four .env values — see settings.server_configured vs.
    # settings.server_fully_configured).
    worker_room_configured: bool = False
    server_cores: Optional[int] = None
    total_workers: int = 0
    # Live runtime activity — jobs actually running right now (ARQ
    # in-progress keys). Changes second-to-second, independent of how many
    # subscriptions are sold.
    busy_workers: int = 0
    free_workers: int = 0
    # Jobs sitting in the queue right now (not yet picked up). One shared
    # pool, first come first served — no per-plan priority (N49).
    queued_jobs: int = 0


class FailedProductOut(BaseModel):
    id: uuid.UUID
    page_id: uuid.UUID
    upload_job_id: Optional[uuid.UUID] = None
    product_name: Optional[str] = None
    category: Optional[str] = None
    raw_row: dict = Field(default_factory=dict)
    stage: str
    reason: str
    llm_model_attempted: Optional[str] = None
    created_at: datetime

    model_config = {"from_attributes": True}


# ── System Monitor (N50) ──────────────────────────────────────────────────

_OPS_HOURS = (1, 3, 6, 12, 24)


def _check_hours(v):
    if v is not None and v not in _OPS_HOURS:
        raise ValueError("must be one of " + ", ".join(map(str, _OPS_HOURS)) + " hours")
    return v


class OpsTokenCreate(BaseModel):
    """First token: what it is for (scope) and how long it lives (hours)."""
    name: str = Field(min_length=1, max_length=100)
    scope: str = "system"
    expires_in_hours: int = 6

    _name = field_validator("name")(_clean)

    @field_validator("scope")
    @classmethod
    def _scope(cls, v: str) -> str:
        if v not in ("system", "messages"):
            raise ValueError("must be 'system' or 'messages'")
        return v

    _hours = field_validator("expires_in_hours")(lambda cls, v: _check_hours(v))


class OpsTokenRegenerate(BaseModel):
    expires_in_hours: Optional[int] = None

    _hours = field_validator("expires_in_hours")(lambda cls, v: _check_hours(v))


class OpsGrantConversation(BaseModel):
    page_id: uuid.UUID
    psid: str = Field(min_length=1, max_length=200)
    mid: str = Field(min_length=1, max_length=400)


class OpsGrantCreate(BaseModel):
    """Second token: the conversations one Messages access token may read. It has
    no time of its own — it lasts as long as that token."""
    model_config = ConfigDict(extra="forbid")
    label: Optional[str] = Field(default=None, max_length=100)
    token_id: uuid.UUID
    conversations: list[OpsGrantConversation] = Field(min_length=1, max_length=50)


class OpsSettingsUpdate(BaseModel):
    log_budget_percent: float = Field(ge=1, le=30)


class ConversationTrim(BaseModel):
    """Delete chosen conversations (by Meta message id) OR keep only the newest N."""
    model_config = ConfigDict(extra="forbid")
    mids: Optional[list[str]] = Field(default=None, min_length=1, max_length=500)
    keep_last: Optional[int] = Field(default=None, ge=1, le=500)

    @model_validator(mode="after")
    def _one_of(self):
        if (self.mids is None) == (self.keep_last is None):
            raise ValueError("Send either mids or keep_last, not both.")
        return self


# ── N68 security ──
import ipaddress as _ipaddress


def _check_ip(v: str) -> str:
    try:
        return str(_ipaddress.ip_address(v.strip()))
    except ValueError:
        raise ValueError("Enter a valid IPv4 or IPv6 address.")


class SecurityAllowCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ip: str
    note: Optional[str] = Field(default=None, max_length=300)
    hours: Optional[int] = Field(default=None, ge=1, le=720)   # None = permanent
    _ip = field_validator("ip")(lambda cls, v: _check_ip(v))


class SecuritySettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_failed_logins: Optional[int] = Field(default=None, ge=3, le=20)
    admin_ip_lock: Optional[bool] = None
