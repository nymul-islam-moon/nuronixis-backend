"""Error classification service - determines if error is transient, permanent, or system."""
import logging
from enum import Enum
from typing import Tuple

logger = logging.getLogger(__name__)


class ErrorType(Enum):
    """Error classification."""
    TRANSIENT = "transient"  # Retry automatically
    PERMANENT = "permanent"  # Send to FailedProduct, user must fix
    SYSTEM = "system"        # Pause all jobs, alert admin


class ErrorStage(Enum):
    """Where the error occurred."""
    VALIDATION = "validation"
    ENRICHMENT = "enrichment"
    EMBEDDING = "embedding"
    STORAGE = "storage"


def classify_error(error: Exception, stage: ErrorStage) -> Tuple[ErrorType, str]:
    """
    Classify an error as transient, permanent, or system.

    Returns:
        Tuple of (ErrorType, human_readable_message)
    """
    error_str = str(error)
    error_type = type(error).__name__

    # === TRANSIENT ERRORS (retry automatically) ===

    if "rate" in error_str.lower() or "rate_limit" in error_type.lower() or "429" in error_str:
        return ErrorType.TRANSIENT, "Rate limit hit - will retry"

    if "timeout" in error_str.lower() or "timed out" in error_str.lower():
        return ErrorType.TRANSIENT, "Connection timeout - will retry"

    if "connection" in error_str.lower() and ("reset" in error_str.lower() or "closed" in error_str.lower()):
        return ErrorType.TRANSIENT, "DB connection reset - will retry"

    if "retry" in error_str.lower():
        return ErrorType.TRANSIENT, "Temporary error - will retry"

    if "available" in error_str.lower() and "resource" in error_str.lower():
        return ErrorType.TRANSIENT, "Resource unavailable - will retry"

    # === PERMANENT ERRORS (user must fix) ===

    if stage == ErrorStage.VALIDATION:
        return ErrorType.PERMANENT, "Validation failed - product data invalid"

    if "token" in error_str.lower() and ("limit" in error_str.lower() or "exceed" in error_str.lower() or "too" in error_str.lower()):
        return ErrorType.PERMANENT, "Product too long - description or name exceeds token limit"

    if "duplicate" in error_str.lower() or "unique" in error_str.lower():
        return ErrorType.PERMANENT, "Product name already exists for this page"

    if "not found" in error_str.lower() and stage == ErrorStage.ENRICHMENT:
        return ErrorType.PERMANENT, "Product not found in database"

    if "validation" in error_str.lower():
        return ErrorType.PERMANENT, "Product validation failed"

    # === SYSTEM ERRORS (halt all processing) ===

    if "api" in error_str.lower() and "key" in error_str.lower():
        return ErrorType.SYSTEM, "OpenAI API key invalid or expired"

    if "authentication" in error_str.lower() or "unauthorized" in error_str.lower():
        return ErrorType.SYSTEM, "API authentication failed"

    if "model" in error_str.lower() and "not found" in error_str.lower():
        return ErrorType.SYSTEM, "OpenAI model not found or not available"

    if "database" in error_str.lower() and ("connect" in error_str.lower() or "conn" in error_str.lower()):
        return ErrorType.SYSTEM, "Cannot connect to database"

    if "out of memory" in error_str.lower():
        return ErrorType.SYSTEM, "Out of memory - system overload"

    # === DEFAULT (treat as transient to be safe) ===
    return ErrorType.TRANSIENT, f"Unexpected error - will retry: {error_type}"


def should_retry(error_type: ErrorType, retry_count: int, max_retries: int = 3) -> bool:
    """
    Determine if we should retry based on error type and retry count.

    Args:
        error_type: Classification of the error
        retry_count: How many times we've already retried
        max_retries: Maximum retries allowed

    Returns:
        True if we should retry, False otherwise
    """
    if error_type == ErrorType.TRANSIENT and retry_count < max_retries:
        return True
    return False


def get_retry_wait_time(retry_count: int) -> float:
    """
    Calculate exponential backoff wait time.

    Retry 1: wait 2 seconds
    Retry 2: wait 4 seconds
    Retry 3: wait 8 seconds

    Args:
        retry_count: How many times we've retried (1-based)

    Returns:
        Wait time in seconds
    """
    return 2 ** retry_count


def format_error_message(error: Exception) -> str:
    """Format error into user-friendly message (max 200 chars)."""
    msg = str(error)
    if len(msg) > 200:
        msg = msg[:197] + "..."
    return f"{type(error).__name__}: {msg}"


def get_error_details(error: Exception) -> dict:
    """Extract detailed error info for logging."""
    import traceback
    return {
        "error_type": type(error).__name__,
        "error_message": str(error),
        "traceback": traceback.format_exc(),
    }
