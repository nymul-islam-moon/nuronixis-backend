"""Router Layer - HTTP Endpoint Handlers

Thin HTTP handlers that delegate to service layer.
No business logic here, just:
- Parse HTTP request
- Call service
- Return HTTP response

Three tiers of endpoints:
- /admin/* — Admin operations (customer management, Meta verification, dev tools)
- /admin-test/* — Testing & QA utilities (product testing, search validation)
- /api/* — Customer/public endpoints (login, products, search, orders, etc.)
"""

from .admin import router as admin_router
from .customer_routes import router as customer_router
from .public_routes import router as public_router

__all__ = ["admin_router", "customer_router", "public_router"]
