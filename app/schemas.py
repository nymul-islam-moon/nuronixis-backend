import re
import uuid
from datetime import datetime
from decimal import Decimal
from pydantic import BaseModel, field_validator, Field
from typing import Optional, Any, List


class AdminLogin(BaseModel):
    email: str
    password: str


class PageCreate(BaseModel):
    """Page registration — admin-supplied credentials only.
    Business profile is set separately by page owner after login.
    Meta is connected separately via POST /admin/pages/{id}/meta.
    page_name is auto-populated from Meta on connection."""
    page_username: str
    page_password: str

    @field_validator("page_username", "page_password")
    @classmethod
    def _not_blank(cls, v):
        if not v or not v.strip():
            raise ValueError("field must not be empty")
        return v.strip()


class BusinessProfileUpdate(BaseModel):
    """Page owner updates their business profile.
    All fields are required for profile to be marked complete."""
    business_address: str
    delivery_charge_default: float
    max_delivery_days: int
    return_policy: str
    cod_enabled: bool
    accepted_payment_methods: list  # [{"method": "bkash", "number": "017..."}, ...]
    delivery_area_overrides: Optional[list] = None  # Optional area-specific overrides
    business_types: Optional[list] = None  # e.g. ["clothing_fashion", "electronics"]

    @field_validator("business_address", "return_policy")
    @classmethod
    def _not_blank(cls, v):
        if not v or not str(v).strip():
            raise ValueError("field must not be empty")
        return v

    @field_validator("delivery_charge_default", "max_delivery_days")
    @classmethod
    def _positive(cls, v):
        if v <= 0:
            raise ValueError("must be greater than 0")
        return v


class PageMetaConnect(BaseModel):
    """Payload for POST /admin/pages/{id}/meta — connects Meta credentials and verifies via Graph API."""
    meta_app_id: str
    meta_app_secret: str
    meta_page_access_token: str
    meta_webhook_verify_token: str

    @field_validator("meta_app_id", "meta_app_secret", "meta_page_access_token", "meta_webhook_verify_token")
    @classmethod
    def _not_blank(cls, v):
        if not v or not v.strip():
            raise ValueError("field must not be empty")
        return v.strip()


class PageLogin(BaseModel):
    page_username: str
    page_password: str


class TokenRefreshRequest(BaseModel):
    refresh_token: str


class BulkPageAction(BaseModel):
    """S3.M1 — one action applied across N pages."""
    action: str  # delete | enable_llm | disable_llm
    page_ids: List[uuid.UUID]


class BulkProductAction(BaseModel):
    """S3.M2 — one action applied across N products."""
    action: str  # delete | activate | deactivate
    product_ids: List[uuid.UUID]


# BusinessProfile — flattened schemas moved below; see BusinessInfoUpdate/BusinessInfoResponse


class SendMessage(BaseModel):
    recipient_psid: str   # the person's page-scoped id (from a received message)
    text: str
    # S4.M7 — optional Meta message tag. Required when outside the 24-h
    # window; ignored inside it. Allowed values: CONFIRMED_EVENT_UPDATE,
    # POST_PURCHASE_UPDATE, ACCOUNT_UPDATE.
    message_tag: Optional[str] = None

    @field_validator("recipient_psid", "text")
    @classmethod
    def _not_blank(cls, v):
        if not v or not v.strip():
            raise ValueError("must not be empty")
        return v.strip()


class ProductResponse(BaseModel):
    id: uuid.UUID
    page_id: uuid.UUID
    product_name: str
    category: str
    price: Decimal
    discount_price: Optional[Decimal] = None
    stock: int
    description: str
    post_link: str
    created_at: datetime

    model_config = {"from_attributes": True}


class PriceStockUpdate(BaseModel):
    """Safe live-product update. Only fields that don't feed identity_text /
    semantic_text / full_text / enriched_metadata — so vectors and LLM output
    stay valid without re-enrichment."""
    price: Optional[Decimal] = None
    discount_price: Optional[Decimal] = None
    stock: Optional[int] = None
    post_link: Optional[str] = None

    @field_validator("price", "discount_price")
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

    @field_validator("post_link")
    @classmethod
    def _post_link_non_empty(cls, v):
        if v is not None and not v.strip():
            raise ValueError("post_link must not be empty")
        return v.strip() if v is not None else v


# BusinessSettings* removed — replaced by BusinessInfoUpdate/BusinessInfoResponse below.


class UploadJobResponse(BaseModel):
    id: uuid.UUID
    page_id: uuid.UUID
    status: str
    total: int
    processed: int
    error: Optional[str] = None
    created_at: datetime

    model_config = {"from_attributes": True}


class OrderItemResponse(BaseModel):
    """A single line item in an Order."""
    product_name: str
    price: Decimal
    quantity: int

class OrderResponse(BaseModel):
    """S8.C6 — fully self-describing order. Customer info + Meta PSID are
    snapshotted on the row itself; no CustomerProfile join."""
    id: uuid.UUID
    page_id: uuid.UUID
    psid: str
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    customer_address: Optional[str] = None
    items: List[OrderItemResponse]
    total_price: Decimal
    delivery_zone: Optional[str] = None
    delivery_charge: Optional[Decimal] = None
    transaction_id: Optional[str] = None
    status: str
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


# --- /page/business-info — single source of truth for anything a customer asks ---
class BusinessInfoUpdate(BaseModel):
    """Operator-editable fields. Send only what you want to change.
    accepted_payment_methods is a list like [{"method":"bkash","number":"017..."}].
    delivery_area_overrides is a list like [{"area":"Dhaka","charge":60}].
    business_types is a list of type keys e.g. ["clothing_fashion","electronics"]."""
    business_address: Optional[str] = None
    delivery_charge_default: Optional[float] = None
    delivery_area_overrides: Optional[list] = None
    max_delivery_days: Optional[int] = None
    return_policy: Optional[str] = None
    cod_enabled: Optional[bool] = None
    accepted_payment_methods: Optional[list] = None
    business_types: Optional[list] = None


class BusinessInfoResponse(BaseModel):
    """Everything the bot / dashboard needs to answer end-customer questions."""
    business_address: Optional[str] = None
    delivery_charge_default: Optional[float] = None
    delivery_area_overrides: list = []
    max_delivery_days: Optional[int] = None
    return_policy: Optional[str] = None
    cod_enabled: bool = False
    accepted_payment_methods: list = []
    business_types: list = []

    model_config = {"from_attributes": True}


class ProductUploadCreate(BaseModel):
    """Page owner submits sparse product data for validation."""
    product_name: str  # required
    post_link: str  # required
    category: Optional[str] = None
    description: Optional[str] = None
    price: Optional[float] = None
    discount_price: Optional[float] = None
    stock: Optional[int] = None


class ProductUploadResponse(BaseModel):
    """Upload request status with validation results."""
    id: uuid.UUID
    page_id: uuid.UUID
    product_name: str
    category: Optional[str]
    description: Optional[str]
    price: Optional[float]
    discount_price: Optional[float] = None
    stock: Optional[int]
    post_link: str
    is_valid: bool
    validation_errors: list = []
    submission_status: str  # draft | submitted_for_review | under_review | approved | rejected | enriching | live
    approval_status: str  # pending | approved | rejected
    rejection_reason: Optional[str] = None  # Why admin rejected
    enrichment_status: str  # pending | processing | done | failed

    # ESTIMATED (at submission time)
    estimated_tokens: Optional[int] = None  # Estimated total tokens
    estimated_cost_usd: Optional[float] = 0  # Estimated cost in USD
    estimated_cost_bdt: Optional[float] = 0  # Estimated cost in BDT

    # ACTUAL (after enrichment completes)
    actual_tokens_input: Optional[int] = 0  # Real LLM input tokens used
    actual_tokens_output: Optional[int] = 0  # Real LLM output tokens generated
    actual_cost_usd: Optional[float] = 0  # Real cost in USD (after approval)
    actual_cost_bdt: Optional[float] = 0  # Real cost in BDT (after approval)

    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class ProductUploadApproveRequest(BaseModel):
    """Admin approves an upload for enrichment."""
    pass


class ProductUploadRejectRequest(BaseModel):
    """Admin rejects an upload with feedback."""
    rejection_reason: str
