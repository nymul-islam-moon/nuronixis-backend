"""Rate Limiting Configuration for API Endpoints.

Uses slowapi (FastAPI rate limiting library) for per-customer and per-IP rate limiting.

Configuration:
  - SEARCH_RATE_LIMIT_PER_CUSTOMER: Requests per minute per authenticated customer (default 60)
  - SEARCH_RATE_LIMIT_PER_IP: Requests per minute per IP address (default 120)
  - Can be configured via environment variables

Entry Points:
  get_rate_limiter() — Get configured limiter instance
"""

import os
import logging
from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from fastapi import Request
from starlette.responses import JSONResponse

logger = logging.getLogger(__name__)

# Configuration (environment variables)
SEARCH_RATE_LIMIT_PER_CUSTOMER = os.getenv("SEARCH_RATE_LIMIT_PER_CUSTOMER", "60")  # per minute
SEARCH_RATE_LIMIT_PER_IP = os.getenv("SEARCH_RATE_LIMIT_PER_IP", "120")  # per minute

# Login rate limit — 5 attempts per 15 minutes per IP by default. Configurable
# so ops can loosen or tighten without a code change. Format follows slowapi's
# limit string grammar: "N/period" where period is second|minute|hour|day
# (plural forms accepted) or a duration like "15minutes".
LOGIN_RATE_LIMIT = os.getenv("LOGIN_RATE_LIMIT", "5/15minutes")

# Token refresh is not a password guess: every open tab refreshes once per
# access-token lifetime, and an office behind one NAT shares an IP. It gets
# its own, much higher limit (S10).
REFRESH_RATE_LIMIT = os.getenv("REFRESH_RATE_LIMIT", "30/minute")

# Initialize limiter. Counters live in Redis so limits hold across uvicorn
# workers and restarts (S13a); if Redis is unreachable slowapi falls back to
# per-process memory instead of failing requests.
from app.core.settings import settings as _settings

limiter = Limiter(
    key_func=get_remote_address,
    storage_uri=_settings.REDIS_URL,
    in_memory_fallback_enabled=True,
)


def custom_rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """Custom handler for rate limit exceeded errors."""
    return JSONResponse(
        status_code=429,
        content={
            "success": False,
            "message": "Too many attempts. Please wait a few minutes and try again.",
            "errors": [],
            "detail": "Rate limit exceeded. Please wait before making another request.",
            "rate_limit_info": str(exc.detail),
        }
    )


def get_customer_rate_limit_key(request: Request, customer_email: str) -> str:
    """Generate rate limit key for per-customer limiting."""
    return f"customer:{customer_email}"


def get_ip_rate_limit_key(request: Request) -> str:
    """Generate rate limit key for per-IP limiting."""
    return f"ip:{get_remote_address(request)}"
