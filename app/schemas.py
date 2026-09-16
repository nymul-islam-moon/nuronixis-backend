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


def _normalize_contact_phone(v):
    """Strip non-digits and require exactly 11. Shared across every schema
    that accepts a contact_phone so the rule lives in one place."""
    if v is None or v == "":
        return None
    digits = re.sub(r"\D", "", v)
    if len(digits) != 11:
        raise ValueError("contact_phone must be exactly 11 digits")
    return digits


class BusinessProfileUpdate(BaseModel):
    """Page owner updates their business profile.
    All fields are required for profile to be marked complete."""
    business_address: str
    contact_phone: Optional[str] = None
    delivery_charge_default: float
    max_delivery_days: int
    return_policy: str
    cod_enabled: bool
    accepted_payment_methods: list  # [{"method": "bkash", "number": "017..."}, ...]
    delivery_area_overrides: Optional[list] = None  # Optional area-specific overrides
    # Weight-tier delivery table: [{"max_kg": 1, "charge": 60}, ..., {"max_kg": null, "charge": 250}]
    # max_kg is the EXCLUSIVE upper bound of each tier; null = catch-all top.
    delivery_weight_tiers: Optional[list] = None
    # Backorder: when true, a cart qty above available stock is split into a
    # normal + preorder line pair instead of being refused.
    backorder_enabled: Optional[bool] = None
    backorder_extra_days: Optional[int] = None
    business_types: Optional[list] = None  # e.g. ["clothing_fashion", "electronics"]
    # Address fields the page owner wants to collect during checkout.
    # Shape: [{"key": <address_key>, "enabled": bool, "required": bool}, ...]
    # Full validation + normalization runs in the service layer.
    address_field_config: Optional[list] = None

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

    _v_contact_phone = field_validator("contact_phone")(_normalize_contact_phone)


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
    category: Optional[str] = None
    price: Optional[Decimal] = None
    discount_price: Optional[Decimal] = None
    stock: Optional[int] = None
    description: Optional[str] = None
    post_link: str
    review_status: Optional[str] = None
    rejection_reason: Optional[str] = None
    sold_count: int = 0
    pending_order_qty: int = 0
    next_refill_qty: Optional[int] = None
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
    """One fulfillment section (normal or preorder) inside an OrderGroup.
    Customer identity, address, and payment live on the parent group.
    Legacy top-level copies are populated during the dual-write phase for
    older clients; new clients should read the `group` payload instead."""
    id: uuid.UUID
    group_id: Optional[uuid.UUID] = None
    section: Optional[str] = None            # "normal" | "preorder"
    page_id: uuid.UUID
    psid: str
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    # Structured BD address — mirrors Order columns during dual-write.
    district: Optional[str] = None
    upazila: Optional[str] = None
    union_area: Optional[str] = None
    post_code: Optional[str] = None
    street_address: Optional[str] = None
    landmark: Optional[str] = None
    items: List[OrderItemResponse]
    total_price: Decimal
    delivery_zone: Optional[str] = None
    delivery_charge: Optional[Decimal] = None
    transaction_id: Optional[str] = None
    payment_phone: Optional[str] = None
    payment_method: Optional[str] = None
    status: str
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class OrderGroupResponse(BaseModel):
    """An OrderGroup — the customer-facing identity for a single checkout.
    Carries the shared customer/address/payment/totals and up to two
    Order sections (normal + preorder) underneath."""
    id: uuid.UUID
    order_code: Optional[str] = None
    page_id: uuid.UUID
    psid: str
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    district: Optional[str] = None
    upazila: Optional[str] = None
    union_area: Optional[str] = None
    post_code: Optional[str] = None
    street_address: Optional[str] = None
    landmark: Optional[str] = None
    subtotal: Optional[Decimal] = None
    delivery_zone: Optional[str] = None
    delivery_charge: Optional[Decimal] = None
    total_price: Optional[Decimal] = None
    transaction_id: Optional[str] = None
    payment_phone: Optional[str] = None
    payment_method: Optional[str] = None
    cleanup_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    sections: list[OrderResponse] = []

    model_config = {"from_attributes": True}


class OrderListResponse(BaseModel):
    count: int
    orders: list[OrderResponse]
    groups: list[OrderGroupResponse] = []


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
    contact_phone: Optional[str] = None
    delivery_charge_default: Optional[float] = None
    delivery_area_overrides: Optional[list] = None
    delivery_weight_tiers: Optional[list] = None
    max_delivery_days: Optional[int] = None
    return_policy: Optional[str] = None
    cod_enabled: Optional[bool] = None
    accepted_payment_methods: Optional[list] = None
    business_types: Optional[list] = None
    backorder_enabled: Optional[bool] = None
    backorder_extra_days: Optional[int] = None
    # [{"key": <address_key>, "enabled": bool, "required": bool}, ...]
    address_field_config: Optional[list] = None
    # Terms & Conditions acceptance. Must be True for save to succeed on a
    # profile that hasn't accepted yet.
    terms_accepted: Optional[bool] = None

    _v_contact_phone = field_validator("contact_phone")(_normalize_contact_phone)


class BusinessInfoResponse(BaseModel):
    """Everything the bot / dashboard needs to answer end-customer questions."""
    business_address: Optional[str] = None
    contact_phone: Optional[str] = None
    delivery_charge_default: Optional[float] = None
    delivery_area_overrides: list = []
    max_delivery_days: Optional[int] = None
    return_policy: Optional[str] = None
    cod_enabled: bool = False
    accepted_payment_methods: list = []
    business_types: list = []
    address_field_config: list = []
    terms_accepted: bool = False
    terms_accepted_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class ProductUploadCreate(BaseModel):
    """Page owner uploads a product (sparse input)."""
    product_name: str
    post_link: str
    category: Optional[str] = None
    description: Optional[str] = None
    price: Optional[float] = None
    discount_price: Optional[float] = None
    stock: Optional[int] = None


class ProductUploadResponse(BaseModel):
    """Product with review workflow status (page owner view)."""
    id: uuid.UUID
    page_id: uuid.UUID
    product_name: str
    category: Optional[str] = None
    description: Optional[str] = None
    price: Optional[float] = None
    discount_price: Optional[float] = None
    stock: Optional[int] = None
    post_link: str
    review_status: str  # pending | submitted | processing | live | rejected | failed
    rejection_reason: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class ProductUploadRejectRequest(BaseModel):
    """Admin rejects a product with feedback."""
    rejection_reason: str
