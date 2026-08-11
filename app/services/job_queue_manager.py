"""Job queue manager - handles concurrency control, rate limiting, and circuit breaking."""
import asyncio
import logging
import time
from datetime import datetime, timedelta
from enum import Enum
from typing import Callable, Optional, Any
from decimal import Decimal

logger = logging.getLogger(__name__)


class CircuitBreakerState(Enum):
    """Circuit breaker states."""
    CLOSED = "closed"          # Normal operation
    OPEN = "open"              # Failing, reject requests
    HALF_OPEN = "half_open"    # Testing recovery


class CircuitBreaker:
    """
    Circuit breaker pattern for OpenAI API failures.

    Prevents cascading failures when external API is down.
    Auto-recovers after timeout.
    """

    def __init__(
        self,
        failure_threshold: int = 5,
        recovery_timeout_seconds: int = 300,
        name: str = "CircuitBreaker"
    ):
        self.name = name
        self.state = CircuitBreakerState.CLOSED
        self.failure_count = 0
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout_seconds
        self.last_failure_time = None
        self.success_count_in_half_open = 0

    def call(self, func: Callable, *args, **kwargs) -> Any:
        """Execute a function through the circuit breaker."""
        if self.state == CircuitBreakerState.OPEN:
            if self._should_attempt_reset():
                self.state = CircuitBreakerState.HALF_OPEN
                self.success_count_in_half_open = 0
                logger.info(f"[CIRCUIT_BREAKER] {self.name} entering HALF_OPEN state")
            else:
                raise Exception(f"Circuit breaker '{self.name}' is OPEN - service unavailable")

        try:
            result = func(*args, **kwargs)
            self._on_success()
            return result
        except Exception as e:
            self._on_failure()
            raise

    async def call_async(self, func: Callable, *args, **kwargs) -> Any:
        """Execute an async function through the circuit breaker."""
        if self.state == CircuitBreakerState.OPEN:
            if self._should_attempt_reset():
                self.state = CircuitBreakerState.HALF_OPEN
                self.success_count_in_half_open = 0
                logger.info(f"[CIRCUIT_BREAKER] {self.name} entering HALF_OPEN state")
            else:
                raise Exception(f"Circuit breaker '{self.name}' is OPEN - service unavailable")

        try:
            result = await func(*args, **kwargs)
            self._on_success()
            return result
        except Exception as e:
            self._on_failure()
            raise

    def _on_success(self):
        """Handle successful call."""
        if self.state == CircuitBreakerState.HALF_OPEN:
            self.success_count_in_half_open += 1
            if self.success_count_in_half_open >= 2:  # 2 successes = fully recovered
                self.state = CircuitBreakerState.CLOSED
                self.failure_count = 0
                logger.info(f"[CIRCUIT_BREAKER] {self.name} recovered to CLOSED state")
        elif self.state == CircuitBreakerState.CLOSED:
            self.failure_count = max(0, self.failure_count - 1)  # Decay failures

    def _on_failure(self):
        """Handle failed call."""
        self.failure_count += 1
        self.last_failure_time = time.time()
        logger.warning(
            f"[CIRCUIT_BREAKER] {self.name} failure {self.failure_count}/{self.failure_threshold}"
        )

        if self.state == CircuitBreakerState.HALF_OPEN:
            # Fail fast in half_open state
            self.state = CircuitBreakerState.OPEN
            logger.error(f"[CIRCUIT_BREAKER] {self.name} tripped back to OPEN")
        elif self.failure_count >= self.failure_threshold:
            self.state = CircuitBreakerState.OPEN
            logger.error(f"[CIRCUIT_BREAKER] {self.name} TRIPPED - too many failures")

    def _should_attempt_reset(self) -> bool:
        """Check if enough time has passed to attempt reset."""
        if not self.last_failure_time:
            return False
        elapsed = time.time() - self.last_failure_time
        return elapsed >= self.recovery_timeout

    def get_state(self) -> dict:
        """Get circuit breaker state for monitoring."""
        return {
            "name": self.name,
            "state": self.state.value,
            "failure_count": self.failure_count,
            "last_failure_time": self.last_failure_time,
        }


class RateLimiter:
    """
    Token bucket rate limiter for API calls.

    Ensures we respect OpenAI rate limits:
    - LLM: 10,000 requests per minute (conservative: 10/min)
    - Embeddings: 3M tokens per minute (conservative: 3 calls/min)
    """

    def __init__(
        self,
        max_calls: int,
        period_seconds: int,
        name: str = "RateLimiter"
    ):
        self.name = name
        self.max_calls = max_calls
        self.period = period_seconds
        self.calls = []  # List of call timestamps
        self.lock = asyncio.Lock()

    async def acquire(self):
        """Wait until we can make another call (async)."""
        async with self.lock:
            now = time.time()
            # Remove calls outside the window
            self.calls = [t for t in self.calls if now - t < self.period]

            if len(self.calls) >= self.max_calls:
                # Wait for oldest call to exit the window
                sleep_time = self.calls[0] + self.period - now
                logger.debug(
                    f"[RATE_LIMITER] {self.name}: at limit, sleeping {sleep_time:.1f}s"
                )
                await asyncio.sleep(sleep_time)
                # Retry recursively to ensure we acquire
                await self.acquire()
            else:
                self.calls.append(now)

    def acquire_sync(self):
        """Wait until we can make another call (sync version)."""
        now = time.time()
        # Remove calls outside the window
        self.calls = [t for t in self.calls if now - t < self.period]

        if len(self.calls) >= self.max_calls:
            # Wait for oldest call to exit the window
            sleep_time = self.calls[0] + self.period - now
            logger.debug(
                f"[RATE_LIMITER] {self.name}: at limit, sleeping {sleep_time:.1f}s"
            )
            time.sleep(sleep_time)
            # Retry recursively
            self.acquire_sync()
        else:
            self.calls.append(now)

    def get_state(self) -> dict:
        """Get rate limiter state for monitoring."""
        return {
            "name": self.name,
            "calls_in_window": len(self.calls),
            "max_calls": self.max_calls,
            "period_seconds": self.period,
            "utilization": len(self.calls) / self.max_calls,
        }


class ConcurrencyLimiter:
    """
    Simple semaphore-based concurrency limiter.

    Ensures no more than N tasks execute concurrently.
    """

    def __init__(self, max_concurrent: int = 4, name: str = "ConcurrencyLimiter"):
        self.name = name
        self.max_concurrent = max_concurrent
        self.semaphore = asyncio.Semaphore(max_concurrent)
        self.active_count = 0
        self.peak_count = 0

    async def acquire(self):
        """Acquire a concurrency slot."""
        await self.semaphore.acquire()
        self.active_count += 1
        self.peak_count = max(self.peak_count, self.active_count)
        logger.debug(
            f"[CONCURRENCY_LIMITER] {self.name}: active={self.active_count}/{self.max_concurrent}"
        )

    def release(self):
        """Release a concurrency slot."""
        self.semaphore.release()
        self.active_count = max(0, self.active_count - 1)

    async def run(self, func: Callable, *args, **kwargs) -> Any:
        """Run function with concurrency control."""
        await self.acquire()
        try:
            return await func(*args, **kwargs)
        finally:
            self.release()

    def get_state(self) -> dict:
        """Get concurrency limiter state for monitoring."""
        return {
            "name": self.name,
            "active": self.active_count,
            "max_concurrent": self.max_concurrent,
            "peak": self.peak_count,
            "utilization": self.active_count / self.max_concurrent,
        }


class JobQueueManager:
    """
    Central manager for all job processing with concurrency + rate limiting.

    Coordinates:
    - Concurrency control (max 4 parallel enrichments)
    - Rate limiting (10 LLM calls/min, 3 embed calls/min)
    - Circuit breaking (auto-pause on API failures)
    - Resource monitoring
    """

    def __init__(self):
        # Concurrency limiters
        self.enrichment_limiter = ConcurrencyLimiter(
            max_concurrent=4,
            name="enrichment"
        )

        # Rate limiters (conservative to avoid API limits)
        self.llm_rate_limiter = RateLimiter(
            max_calls=10,      # 10 calls per minute
            period_seconds=60,
            name="llm"
        )
        self.embed_rate_limiter = RateLimiter(
            max_calls=3,       # 3 embed calls per minute
            period_seconds=60,
            name="embeddings"
        )

        # Circuit breakers
        self.openai_circuit_breaker = CircuitBreaker(
            failure_threshold=5,
            recovery_timeout_seconds=300,  # 5 minutes
            name="openai"
        )

        logger.info("[JOB_QUEUE_MANAGER] Initialized with concurrency limits")

    async def acquire_enrichment_slot(self):
        """Wait for an enrichment concurrency slot."""
        await self.enrichment_limiter.acquire()

    def release_enrichment_slot(self):
        """Release an enrichment concurrency slot."""
        self.enrichment_limiter.release()

    async def acquire_llm_quota(self):
        """Wait for LLM rate limit quota."""
        await self.llm_rate_limiter.acquire()

    async def acquire_embed_quota(self):
        """Wait for embedding rate limit quota."""
        await self.embed_rate_limiter.acquire()

    def get_status(self) -> dict:
        """Get overall queue status for monitoring."""
        return {
            "concurrency": self.enrichment_limiter.get_state(),
            "llm_rate_limiter": self.llm_rate_limiter.get_state(),
            "embed_rate_limiter": self.embed_rate_limiter.get_state(),
            "circuit_breaker": self.openai_circuit_breaker.get_state(),
        }


# Global singleton instance
_job_queue_manager: Optional[JobQueueManager] = None


def get_job_queue_manager() -> JobQueueManager:
    """Get or create the global job queue manager."""
    global _job_queue_manager
    if _job_queue_manager is None:
        _job_queue_manager = JobQueueManager()
    return _job_queue_manager
