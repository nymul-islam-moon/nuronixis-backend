"""Admin-side Pydantic schemas for plans, subscriptions, payments, audit.

Uses Pydantic v2 style (`model_config = {"from_attributes": True}`) to match
the existing `app/schemas.py` conventions.
"""
import uuid
from datetime import datetime
from typing import Optional, List
from pydantic import BaseModel, Field, field_validator


# ---- Plans ----------------------------------------------------------------
class PlanCreate(BaseModel):
    display_name: str
    price_cents: int = Field(ge=0)
    currency: str = "BDT"
    duration_days: int = Field(gt=0)
    is_active: bool = True

    @field_validator("display_name", "currency")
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
    is_active: Optional[bool] = None


class PlanOut(BaseModel):
    id: uuid.UUID
    code: str
    display_name: str
    price_cents: int
    currency: str
    duration_days: int
    is_active: bool
    created_at: datetime

    model_config = {"from_attributes": True}


# ---- Subscriptions --------------------------------------------------------
class SubscriptionCreate(BaseModel):
    page_id: uuid.UUID
    plan_id: uuid.UUID
    notes: Optional[str] = None


class SubscriptionActivate(BaseModel):
    notes: Optional[str] = None


class SubscriptionCancel(BaseModel):
    reason: Optional[str] = None


class SubscriptionOut(BaseModel):
    id: uuid.UUID
    page_id: uuid.UUID
    plan_id: Optional[uuid.UUID] = None
    plan_name: str
    plan_duration_days: int
    plan_price: float
    currency: str
    status: str
    activated_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    cancelled_at: Optional[datetime] = None
    approved_by_admin_id: Optional[uuid.UUID] = None
    approval_notes: Optional[str] = None
    approval_timestamp: Optional[datetime] = None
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
    id: uuid.UUID
    subscription_id: uuid.UUID
    amount_cents: int
    currency: str
    method: str
    receipt_ref: Optional[str] = None
    note: Optional[str] = None
    received_at: datetime
    recorded_by_admin_id: uuid.UUID
    created_at: datetime

    model_config = {"from_attributes": True}


# ---- LLM Activation Setup (single-shot subscription + payment) ------------
class LLMActivationSetup(BaseModel):
    """Admin sets up billing for a page in one call: plan + payment recorded.
    Clock does NOT start here — it starts when admin calls llm/activate."""
    plan_id: uuid.UUID
    amount_paid_cents: int = Field(gt=0)
    payment_method: str  # cash | bkash | nagad | bank_transfer | card | other
    receipt_ref: Optional[str] = None
    note: Optional[str] = None

    @field_validator("payment_method")
    @classmethod
    def _method(cls, v):
        allowed = {"cash", "bkash", "nagad", "bank_transfer", "card", "other"}
        if v not in allowed:
            raise ValueError(f"must be one of {sorted(allowed)}")
        return v

