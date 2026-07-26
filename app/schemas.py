import re
import uuid
from datetime import datetime
from decimal import Decimal
from pydantic import BaseModel, field_validator, Field
from typing import Optional, Any, List


class AdminLogin(BaseModel):
    email: str
    password: str


class CustomerLogin(BaseModel):
    email: str
    password: str


class CustomerCreate(BaseModel):
    email: str
    password: str
    name: str
    phone: Optional[str] = None

    @field_validator("email")
    @classmethod
    def _email(cls, v):
        v = (v or "").strip()
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", v):
            raise ValueError("must be a valid email address")
        return v

    @field_validator("password")
    @classmethod
    def _password(cls, v):
        if not v or len(v) < 6:
            raise ValueError("must be at least 6 characters long")
        return v

    @field_validator("name")
    @classmethod
    def _name(cls, v):
        if not v or not v.strip():
            raise ValueError("name must not be empty")
        return v.strip()


class CustomerUpdate(BaseModel):
    """Admin-side partial update for a customer. Every field is optional —
    only fields present in the request body get changed."""
    email: Optional[str] = None
    password: Optional[str] = None
    name: Optional[str] = None
    phone: Optional[str] = None

    @field_validator("email")
    @classmethod
    def _email(cls, v):
        if v is None:
            return v
        v = v.strip()
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", v):
            raise ValueError("must be a valid email address")
        return v

    @field_validator("password")
    @classmethod
    def _password(cls, v):
        if v is None:
            return v
        if len(v) < 6:
            raise ValueError("must be at least 6 characters long")
        return v

    @field_validator("name")
    @classmethod
    def _name(cls, v):
        if v is None:
            return v
        if not v.strip():
            raise ValueError("name must not be empty")
        return v.strip()


class PageCreate(BaseModel):
    page_username: str
    page_password: str
    meta_app_id: str
    meta_app_secret: str
    meta_page_access_token: str
    meta_webhook_verify_token: str
    meta_page_id: Optional[str] = None

    @field_validator("page_username", "page_password",
                     "meta_app_id", "meta_app_secret",
                     "meta_page_access_token", "meta_webhook_verify_token")
    @classmethod
    def _not_blank(cls, v):
        if not v or not v.strip():
            raise ValueError("field must not be empty")
        return v.strip()


class PageLogin(BaseModel):
    page_username: str
    page_password: str


# BusinessProfile — flattened schemas moved below; see BusinessInfoUpdate/BusinessInfoResponse


class LLMSubscriptionRequest(BaseModel):
    page_id: uuid.UUID
    plan_name: str  # starter_7d, pro_15d, premium_30d, enterprise_custom
    plan_duration_days: int
    plan_price: float
    currency: str = "BDT"


class LLMSubscriptionResponse(BaseModel):
    id: uuid.UUID
    page_id: uuid.UUID
    plan_name: str
    plan_duration_days: int
    plan_price: float
    currency: str
    status: str
    activated_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    requested_by_customer_id: Optional[uuid.UUID] = None
    approved_by_admin_id: Optional[uuid.UUID] = None
    approval_notes: Optional[str] = None
    approval_timestamp: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class AdminSubscriptionApproval(BaseModel):
    subscription_id: uuid.UUID
    approval_status: str  # approved or rejected
    approval_notes: Optional[str] = None
    activation_date: Optional[datetime] = None
    expiry_date: datetime


class SendMessage(BaseModel):
    recipient_psid: str   # the person's page-scoped id (from a received message)
    text: str

    @field_validator("recipient_psid", "text")
    @classmethod
    def _not_blank(cls, v):
        if not v or not v.strip():
            raise ValueError("must not be empty")
        return v.strip()


class ProductResponse(BaseModel):
    id: uuid.UUID
    customer_id: uuid.UUID
    product_name: str
    category: str
    price: Decimal
    discount_price: Optional[Decimal] = None
    stock: int
    description: str
    post_link: str
    attributes: dict[str, Any]
    search_text: Optional[str] = None
    created_at: datetime

    model_config = {"from_attributes": True}


class PriceStockUpdate(BaseModel):
    """Lightweight price/stock-only update (no LLM, no embeddings, no enrichment)."""
    price: Optional[Decimal] = None  # Optional: update price if provided
    stock: Optional[int] = None      # Optional: update stock if provided

    @field_validator("price")
    @classmethod
    def _price_non_negative(cls, v):
        if v is not None and v < 0:
            raise ValueError("price must be non-negative")
        return v

    @field_validator("stock")
    @classmethod
    def _stock_non_negative(cls, v):
        if v is not None and v < 0:
            raise ValueError("stock must be non-negative")
        return v


# BusinessSettings* removed — replaced by BusinessInfoUpdate/BusinessInfoResponse below.


class UploadJobResponse(BaseModel):
    id: uuid.UUID
    customer_id: uuid.UUID
    status: str
    total: int
    processed: int
    error: Optional[str] = None
    created_at: datetime

    model_config = {"from_attributes": True}


class OrderItemResponse(BaseModel):
    """A single line item in an Order (snapshot from CartItem at checkout)."""
    product_name: str
    price: Decimal
    quantity: int

class OrderResponse(BaseModel):
    """A single order enriched with its end-customer's CustomerProfile details
    (psid, name/phone/address, trust_score) so the business owner sees the whole
    picture — who ordered, their saved contact info, and their standing — in one
    row without a second lookup. Now includes all line items from the order."""
    id: uuid.UUID
    customer_profile_id: uuid.UUID
    customer_psid: str                                   # from the related CustomerProfile
    customer_name: Optional[str] = None                  # from CustomerProfile
    customer_phone: Optional[str] = None                 # from CustomerProfile
    customer_address: Optional[str] = None               # from CustomerProfile
    items: List[OrderItemResponse]                       # all line items in the order
    total_price: Decimal                                 # sum of all items + delivery_charge
    delivery_zone: Optional[str] = None
    delivery_charge: Optional[Decimal] = None
    transaction_id: Optional[str] = None
    status: str
    trust_score: Optional[Decimal] = None                # from CustomerProfile — owner sees it at a glance
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class OrderListResponse(BaseModel):
    count: int
    orders: list[OrderResponse]


class RowError(BaseModel):
    row: int
    product_name: Optional[str] = None
    issues: list[str]


class UploadValidationErrorResponse(BaseModel):
    valid: bool
    total_rows: int
    invalid_row_count: int
    errors: list[RowError]


# --- /api/settings — System/Service Control ---
class SettingsUpdate(BaseModel):
    system_active: Optional[bool] = None
    timezone: Optional[str] = None
    weekly_schedule: Optional[dict] = None  # {"monday": {"start": "09:00", "end": "21:00"}, ...}
    enable_ai_responses: Optional[bool] = None
    enable_webhook: Optional[bool] = None
    response_timeout_seconds: Optional[int] = None
    max_daily_messages_per_customer: Optional[int] = None
    language_preference: Optional[str] = None


class SettingsResponse(BaseModel):
    system_active: bool
    timezone: str
    weekly_schedule: dict
    enable_ai_responses: bool
    enable_webhook: bool
    response_timeout_seconds: int
    max_daily_messages_per_customer: Optional[int] = None
    language_preference: Optional[str] = None

    model_config = {"from_attributes": True}


# --- /page/business-info — single source of truth for anything a customer asks ---
class BusinessInfoUpdate(BaseModel):
    """Operator-editable fields. Send only what you want to change.
    accepted_payment_methods is a dict like {"bkash":"017...","nagad":"...","cod":true,"card":true}."""
    business_address: Optional[str] = None
    delivery_charge_inside: Optional[float] = None
    delivery_charge_outside: Optional[float] = None
    max_delivery_days: Optional[int] = None
    return_policy: Optional[str] = None
    accepted_payment_methods: Optional[dict] = None


class BusinessInfoResponse(BaseModel):
    """Everything the bot / dashboard needs to answer end-customer questions.
    catalog_summary_bn/en are auto-generated per product upload — read-only."""
    business_address: Optional[str] = None
    delivery_charge_inside: Optional[float] = None
    delivery_charge_outside: Optional[float] = None
    max_delivery_days: Optional[int] = None
    return_policy: Optional[str] = None
    accepted_payment_methods: dict
    catalog_summary_bn: Optional[str] = None
    catalog_summary_en: Optional[str] = None

    model_config = {"from_attributes": True}


# --- /api/analytics — Usage Analytics (Future Implementation) ---
class AnalyticsResponse(BaseModel):
    status: str
    message: str
    roadmap: dict
