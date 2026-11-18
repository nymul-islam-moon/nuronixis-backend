from enum import Enum


class SaleStatus(str, Enum):
    CONTINUE = "continue"  # sold normally (stock + backorder decide stock-out / preorder)
    HOLD     = "hold"      # hidden from the bot entirely; kept for later


class ReviewStatus(str, Enum):
    PENDING    = "pending"     # uploaded, not yet submitted for review
    SUBMITTED  = "submitted"   # page owner submitted for admin review
    PROCESSING = "processing"  # admin approved, ARQ enrichment running
    LIVE       = "live"        # enrichment done, searchable by customers
    REJECTED   = "rejected"    # admin decision — page owner must fix and resubmit
    FAILED     = "failed"      # enrichment system failure — admin can retry


class SubscriptionState(str, Enum):
    INACTIVE = "inactive"
    ACTIVE   = "active"
    HALTED   = "halted"
    GRACE    = "grace"


class LedgerKind(str, Enum):
    """What an entitlement_ledger row moves — product slots or messages."""
    PRODUCT_SLOT = "product_slot"
    MESSAGE      = "message"


class LedgerReason(str, Enum):
    """Why an entitlement_ledger row exists. Five reasons, no upgrade/rollover:
    a period grants once, may be topped up in-period, and forfeits its
    leftovers at expiry."""
    INITIAL_GRANT         = "initial_grant"          # new period assigned
    ADMIN_TOPUP           = "admin_topup"            # mid-period admin top-up
    UPLOAD_CONSUME        = "upload_consume"         # product uploaded, -1 slot
    FAILED_PRODUCT_REFUND = "failed_product_refund"  # product FAILED, +1 slot
    MESSAGE_CONSUME       = "message_consume"        # bot replied, -1 message


class PeriodStatus(str, Enum):
    """A subscription period is live or done. No `superseded` — a new plan is
    only ever bought after the previous period has ended."""
    ACTIVE  = "active"
    EXPIRED = "expired"


class CatalogStatus(str, Enum):
    NEW               = "new"
    ACTIVE            = "active"
    MESSAGES_DEPLETED = "messages_depleted"
    ACCESS_LAPSED     = "access_lapsed"
    DELETED           = "deleted"


class OrderStatus(str, Enum):
    AWAITING_ADMIN_REVIEW       = "awaiting_admin_review"
    AWAITING_PAYMENT_CORRECTION = "awaiting_payment_correction"
    PREORDER                    = "preorder"
    CONFIRMED                   = "confirmed"
    CANCELLED                   = "cancelled"


class UploadJobStatus(str, Enum):
    PENDING    = "pending"
    PROCESSING = "processing"
    DONE       = "done"
    FAILED     = "failed"


class JobTrackerStatus(str, Enum):
    PENDING    = "pending"
    PROCESSING = "processing"
    COMPLETED  = "completed"
    FAILED     = "failed"


class FailedProductStage(str, Enum):
    VALIDATION = "validation"
    ENRICHMENT = "enrichment"
    EMBEDDING  = "embedding"
    STORAGE    = "storage"


class FailedProductErrorType(str, Enum):
    TRANSIENT = "transient"
    PERMANENT = "permanent"
    SYSTEM    = "system"


class NormalizationTier(str, Enum):
    THIN   = "thin"
    NORMAL = "normal"
    HEAVY  = "heavy"


class NormalizationStatus(str, Enum):
    OK      = "ok"
    PARTIAL = "partial"
    FAILED  = "failed"


class ConversationPhase(str, Enum):
    DISCOVERY      = "discovery"
    PRODUCT_SEARCH = "product_search"
    CHECKOUT       = "checkout"


class WebhookEventStatus(str, Enum):
    RECEIVED   = "received"
    PROCESSING = "processing"
    PROCESSED  = "processed"
    FAILED     = "failed"


class PaymentMethod(str, Enum):
    CASH          = "cash"
    BKASH         = "bkash"
    NAGAD         = "nagad"
    BANK_TRANSFER = "bank_transfer"
    OTHER         = "other"
