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
