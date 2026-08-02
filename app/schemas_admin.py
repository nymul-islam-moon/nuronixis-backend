"""Admin-side Pydantic schemas for the three SKU catalogs:
server access tiers, product packs, message packs.

See master plan section 11 for pricing spec.
"""
import uuid
from datetime import datetime
from typing import Optional
from pydantic import BaseModel, Field, field_validator


def _clean(v: str) -> str:
    if not v or not v.strip():
        raise ValueError("must not be empty")
    return v.strip()


# ── SKU 1 — Server Access Tiers ────────────────────────────────────────────

class ServerTierCreate(BaseModel):
    code: str
    display_name: str
    catalog_max: int = Field(gt=0)
    price_cents: int = Field(ge=0)
    duration_days: int = Field(gt=0, default=30)
    description: Optional[str] = None
    is_active: bool = True

    @field_validator("code", "display_name")
    @classmethod
    def _v(cls, v): return _clean(v)


class ServerTierUpdate(BaseModel):
    display_name: Optional[str] = None
    catalog_max: Optional[int] = Field(default=None, gt=0)
    price_cents: Optional[int] = Field(default=None, ge=0)
    duration_days: Optional[int] = Field(default=None, gt=0)
    description: Optional[str] = None
    is_active: Optional[bool] = None


class ServerTierOut(BaseModel):
    id: uuid.UUID
    code: str
    display_name: str
    catalog_max: int
    price_cents: int
    duration_days: int
    description: Optional[str] = None
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


# ── SKU 2 — Product Packs ──────────────────────────────────────────────────

class ProductPackCreate(BaseModel):
    code: str
    display_name: str
    product_slots: int = Field(gt=0)
    price_cents: int = Field(ge=0)
    description: Optional[str] = None
    is_active: bool = True

    @field_validator("code", "display_name")
    @classmethod
    def _v(cls, v): return _clean(v)


class ProductPackUpdate(BaseModel):
    display_name: Optional[str] = None
    product_slots: Optional[int] = Field(default=None, gt=0)
    price_cents: Optional[int] = Field(default=None, ge=0)
    description: Optional[str] = None
    is_active: Optional[bool] = None


class ProductPackOut(BaseModel):
    id: uuid.UUID
    code: str
    display_name: str
    product_slots: int
    price_cents: int
    description: Optional[str] = None
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


# ── SKU 3 — Message Packs ──────────────────────────────────────────────────

class MessagePackCreate(BaseModel):
    code: str
    display_name: str
    messages: int = Field(gt=0)
    price_cents: int = Field(ge=0)
    description: Optional[str] = None
    is_active: bool = True

    @field_validator("code", "display_name")
    @classmethod
    def _v(cls, v): return _clean(v)


class MessagePackUpdate(BaseModel):
    display_name: Optional[str] = None
    messages: Optional[int] = Field(default=None, gt=0)
    price_cents: Optional[int] = Field(default=None, ge=0)
    description: Optional[str] = None
    is_active: Optional[bool] = None


class MessagePackOut(BaseModel):
    id: uuid.UUID
    code: str
    display_name: str
    messages: int
    price_cents: int
    description: Optional[str] = None
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


# ── Page Accounts + Purchases + Cost Logs ─────────────────────────────────

_PAYMENT_METHODS = {"cash", "bkash", "nagad", "bank_transfer", "other"}


class PageAccountOut(BaseModel):
    id: uuid.UUID
    page_id: uuid.UUID
    server_tier_id: Optional[uuid.UUID] = None
    server_paid_until: Optional[datetime] = None
    server_status: str
    product_slots_purchased: int
    product_slots_used: int
    product_slots_remaining: int
    messages_remaining: int
    messages_depleted_at: Optional[datetime] = None
    catalog_status: str
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class PurchaseCreate(BaseModel):
    sku_type: str                    # server_access | product_pack | message_pack
    sku_ref_id: uuid.UUID            # id of the tier / pack row
    amount_paid_cents: int = Field(gt=0)
    payment_method: str
    payment_ref: Optional[str] = None
    payment_note: Optional[str] = None

    @field_validator("sku_type")
    @classmethod
    def _sku(cls, v):
        allowed = {"server_access", "product_pack", "message_pack"}
        if v not in allowed:
            raise ValueError(f"sku_type must be one of {sorted(allowed)}")
        return v

    @field_validator("payment_method")
    @classmethod
    def _pay(cls, v):
        if v not in _PAYMENT_METHODS:
            raise ValueError(f"payment_method must be one of {sorted(_PAYMENT_METHODS)}")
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


class CostLogOut(BaseModel):
    id: uuid.UUID
    page_id: Optional[uuid.UUID] = None
    operation: str
    model: Optional[str] = None
    tokens_input: Optional[int] = None
    tokens_output: Optional[int] = None
    cost_usd: Optional[float] = None
    cost_bdt: float
    endpoint: Optional[str] = None
    created_at: datetime

    model_config = {"from_attributes": True}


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
