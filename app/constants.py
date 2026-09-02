from enum import Enum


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


class CatalogStatus(str, Enum):
    NEW               = "new"
    ACTIVE            = "active"
    MESSAGES_DEPLETED = "messages_depleted"
    ACCESS_LAPSED     = "access_lapsed"
    DELETED           = "deleted"


class OrderStatus(str, Enum):
    DRAFT               = "draft"
    PENDING             = "pending"
    AWAITING_ADMIN_REVIEW = "awaiting_admin_review"
    CONFIRMED           = "confirmed"
    REJECTED            = "rejected"
    CANCELLED           = "cancelled"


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
