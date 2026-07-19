"""Shared Dependencies - DI factories for services.

Provides centralized service instantiation with dependency injection.
"""

from sqlalchemy.orm import Session
from app.database import get_db
from app.services import (
    ProductUploadService,
    ProductSearchService,
    InventoryService,
    OrderManagementService,
    ProductManagementService,
    CustomerProfileService,
    SettingsService,
    MessagingService,
)


class Services:
    """Container for all services."""

    def __init__(self, db: Session):
        """Initialize all services with DB session.

        Args:
            db: SQLAlchemy Session from FastAPI dependency
        """
        self.db = db
        self.upload = ProductUploadService(db)
        self.search = ProductSearchService(db)
        self.inventory = InventoryService(db)
        self.orders = OrderManagementService(db)
        self.products = ProductManagementService(db)
        self.profiles = CustomerProfileService(db)
        self.settings = SettingsService(db)
        self.messaging = MessagingService(db)


def get_services(db: Session = Depends(get_db)) -> Services:
    """Factory function for service container.

    Usage in endpoints:
        @app.get("/something")
        def my_endpoint(services: Services = Depends(get_services)):
            services.search.search_products_hybrid(...)
    """
    return Services(db)
