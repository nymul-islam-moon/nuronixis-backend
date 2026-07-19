"""Public Routes - Unauthenticated endpoints.

Includes:
- POST /webhook (Meta Messenger webhook)
- GET /webhook (Meta webhook verification challenge)
- GET /health (health check)

No authentication required.
"""

from fastapi import APIRouter

router = APIRouter(tags=["public"])

# TODO: Migrate public endpoints from main.py to here
# Examples:
# - POST /webhook
# - GET /webhook
# - GET /health
