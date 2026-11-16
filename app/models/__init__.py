"""Every table of the app, grouped by domain. `from app import models; models.Page` works as before."""
from app.core.database import Base  # noqa: F401 - models.Base
from .accounts import Admin, Page, BusinessProfile, AccountDeletionRequest, ManagerRequest, MetaDeletionRequest
from .billing import BundlePack, GlobalConfig, PageAccount, Purchase, SubscriptionPeriod, EntitlementLedger, PageCostSummary
from .catalog import EMBEDDING_DIM, Product, UploadJob, FailedProduct, JobTracker, StockRequest, AttributeType, ProductCode
from .customers import ConversationSession, OrderGroup, Order, OrderItem, CustomerCheckoutInfo, FlaggedCustomer, WebhookEvent
from .ai import AiApiError, AiCredential
from .ops import AdminNotification, SystemErrorGroup, OpsToken, TesterRun, OpsAccessLog

__all__ = [
    "Base",
    "Admin",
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
    "CustomerCheckoutInfo",
    "FlaggedCustomer",
    "WebhookEvent",
    "SystemErrorGroup",
    "OpsToken",
    "TesterRun",
    "OpsAccessLog",
]
