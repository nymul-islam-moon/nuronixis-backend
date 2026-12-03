"""Every table of the app, grouped by domain. `from app import models; models.Page` works as before."""
from app.core.database import Base  # noqa: F401 - models.Base
from .accounts import Admin, Page, BusinessProfile, AccountDeletionRequest, ManagerRequest, MetaDeletionRequest
from .billing import BundlePack, GlobalConfig, PageAccount, Purchase, SubscriptionPeriod, EntitlementLedger, PageCostSummary
from .catalog import EMBEDDING_DIM, Product, UploadJob, FailedProduct, JobTracker, StockRequest, AttributeType, ProductCode
from .customers import ConversationSession, OrderGroup, Order, OrderItem, FlaggedCustomer, WebhookEvent, PageCustomer
from .ai import AiApiError, AiCredential
from .sheets import GoogleSheetLink, ScheduledJob
from .ops import SystemStat, AdminNotification, SystemErrorGroup, OpsToken, TesterRun, OpsAccessLog
from .site import FaqItem, ShopReview

__all__ = [
    "Base",
    "FaqItem", "ShopReview",
    "Admin",
    "PageCustomer",
    "SystemStat",
    "AdminNotification",
    "AiApiError",
    "AiCredential",
    "Page",
    "BusinessProfile",
    "AccountDeletionRequest",
    "ManagerRequest",
    "MetaDeletionRequest",
    "BundlePack",
    "GlobalConfig",
    "PageAccount",
    "Purchase",
    "SubscriptionPeriod",
    "EntitlementLedger",
    "PageCostSummary",
    "EMBEDDING_DIM",
    "Product",
    "UploadJob",
    "FailedProduct",
    "JobTracker",
    "StockRequest",
    "AttributeType",
    "ProductCode",
    "ConversationSession",
    "OrderGroup",
    "Order",
    "OrderItem",
    "GoogleSheetLink",
    "ScheduledJob",
    "FlaggedCustomer",
    "WebhookEvent",
    "SystemErrorGroup",
    "OpsToken",
    "TesterRun",
    "OpsAccessLog",
]
