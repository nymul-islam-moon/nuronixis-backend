"""Router Layer - HTTP Endpoint Handlers

Thin HTTP handlers that delegate to service layer.
No business logic here, just:
- Parse HTTP request
- Call service
- Return HTTP response

Two tiers of endpoints:
- /admin/* — Admin operations (Page management, Meta verification, product review, dev tools)
- /page/* — Page operator endpoints (page dashboard, product submission, orders)
"""

from .admin import router as admin_router

__all__ = ["admin_router"]
