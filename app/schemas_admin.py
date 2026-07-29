"""Admin-side Pydantic schemas for plans and subscriptions."""
import uuid
from datetime import datetime
from typing import Optional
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
    """Admin creates a subscription for a page in one call: plan + payment recorded.
    Subscription queues to start at next midnight; LLM activates automatically then."""
    plan_id: uuid.UUID
    amount_paid_cents: int = Field(gt=0)
    payment_method: str  # cash | bkash | nagad | bank_transfer | other
    payment_ref: Optional[str] = None
    payment_note: Optional[str] = None

    @field_validator("payment_method")
    @classmethod
    def _method(cls, v):
        allowed = {"cash", "bkash", "nagad", "bank_transfer", "other"}
        if v not in allowed:
            raise ValueError(f"must be one of {sorted(allowed)}")
        return v


class SubscriptionDaysAdjust(BaseModel):
    """Add or deduct days from a subscription (active or queued only).
    Positive adjustment_days adds days; negative deducts. Result must be >= 1."""
    adjustment_days: int = Field(..., ne=0)
    note: Optional[str] = None


class SubscriptionPaymentUpdate(BaseModel):
    """Correct payment details after creation. Only provided fields are updated."""
    payment_method: Optional[str] = None
    payment_ref: Optional[str] = None
    payment_note: Optional[str] = None

    @field_validator("payment_method")
    @classmethod
    def _method(cls, v):
        if v is None:
            return v
        allowed = {"cash", "bkash", "nagad", "bank_transfer", "other"}
        if v not in allowed:
            raise ValueError(f"must be one of {sorted(allowed)}")
        return v


class SubscriptionOut(BaseModel):
    id: uuid.UUID
    page_id: uuid.UUID
    plan_id: uuid.UUID
    remaining_days: int
    starts_at: datetime
    status: str
    amount_paid_cents: Optional[int] = None
    payment_method: Optional[str] = None
    payment_ref: Optional[str] = None
    payment_note: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
