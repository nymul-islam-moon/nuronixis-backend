"""Admin-side Pydantic schemas for plans, subscriptions, payments, audit.

Uses Pydantic v2 style (`model_config = {"from_attributes": True}`) to match
the existing `app/schemas.py` conventions.
"""
from datetime import datetime
from typing import Optional, List
from pydantic import BaseModel, Field, field_validator


# ---- Plans ----------------------------------------------------------------
class PlanCreate(BaseModel):
    code: str
    display_name: str
    price_cents: int = Field(ge=0)
    currency: str = "BDT"
    duration_days: int = Field(gt=0)
    monthly_message_limit: Optional[int] = None
    monthly_upload_limit: Optional[int] = None
    max_concurrent_conversations: Optional[int] = None
    is_active: bool = True

    @field_validator("code", "display_name", "currency")
    @classmethod
    def _not_blank(cls, v):
        if not v or not v.strip():
            raise ValueError("must not be empty")
        return v.strip()


class PlanUpdate(BaseModel):
    display_name: Optional[str] = None
    price_cents: Optional[int] = Field(default=None, ge=0)
    currency: Optional[str] = None
    duration_days: Optional[int] = Field(default=None, gt=0)
    monthly_message_limit: Optional[int] = None
    monthly_upload_limit: Optional[int] = None
    max_concurrent_conversations: Optional[int] = None
    is_active: Optional[bool] = None


class PlanOut(BaseModel):
    id: int
    code: str
    display_name: str
    price_cents: int
    currency: str
    duration_days: int
    monthly_message_limit: Optional[int] = None
    monthly_upload_limit: Optional[int] = None
    max_concurrent_conversations: Optional[int] = None
    is_active: bool
    created_at: datetime

    model_config = {"from_attributes": True}


# ---- Subscriptions --------------------------------------------------------
class SubscriptionCreate(BaseModel):
    page_id: int
    plan_id: int
    notes: Optional[str] = None


class SubscriptionActivate(BaseModel):
    notes: Optional[str] = None


class SubscriptionCancel(BaseModel):
    reason: Optional[str] = None


class SubscriptionOut(BaseModel):
    id: int
    page_id: int
    plan_id: Optional[int] = None
    plan_name: str
    plan_duration_days: int
    plan_price: float
    currency: str
    status: str
    activated_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    cancelled_at: Optional[datetime] = None
    approved_by_admin_id: Optional[int] = None
    approval_notes: Optional[str] = None
    approval_timestamp: Optional[datetime] = None
    monthly_message_limit: int
    monthly_product_upload_limit: int
    max_concurrent_conversations: int
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


# ---- Payments -------------------------------------------------------------
class PaymentCreate(BaseModel):
    amount_cents: int = Field(gt=0)
    currency: str = "BDT"
    method: str  # cash | bkash | nagad | bank_transfer | other
    receipt_ref: Optional[str] = None
    note: Optional[str] = None
    received_at: Optional[datetime] = None

    @field_validator("method")
    @classmethod
    def _method(cls, v):
        allowed = {"cash", "bkash", "nagad", "bank_transfer", "other"}
        if v not in allowed:
            raise ValueError(f"must be one of {sorted(allowed)}")
        return v


class PaymentOut(BaseModel):
    id: int
    subscription_id: int
    amount_cents: int
    currency: str
    method: str
    receipt_ref: Optional[str] = None
    note: Optional[str] = None
    received_at: datetime
    recorded_by_admin_id: int
    created_at: datetime

    model_config = {"from_attributes": True}


# ---- Audit ----------------------------------------------------------------
class AdminActionOut(BaseModel):
    id: int
    admin_id: int
    action_type: str
    target_type: str
    target_id: str
    action_details: Optional[dict] = None
    created_at: datetime

    model_config = {"from_attributes": True}


class AuditListResponse(BaseModel):
    total: int
    page: int
    size: int
    items: List[AdminActionOut]
