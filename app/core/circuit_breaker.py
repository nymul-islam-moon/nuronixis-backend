"""S9.M3 — generic circuit breaker.

Counts consecutive failures on a guarded call site. After
`failure_threshold` failures the breaker OPENS: further calls
short-circuit with `CircuitOpenError` for `open_seconds`. When the
cool-down elapses, the next call is admitted (half-open); a success
resets the breaker, a failure re-opens it.

Thread-safe (per-instance lock). No async lock needed — the state
transitions are fast enough that contention across event-loop tasks
is a non-issue at our scale.
"""
from __future__ import annotations

import time
import threading


class CircuitOpenError(Exception):
    """Raised when a guarded call is rejected because the breaker is open."""


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        failure_threshold: int = 3,
        open_seconds: float = 60.0,
    ) -> None:
        self.name = name
        self.failure_threshold = failure_threshold
        self.open_seconds = open_seconds
        self._consec_failures = 0
        self._opened_at: float = 0.0
        self._lock = threading.Lock()

    def is_open(self) -> bool:
        with self._lock:
            if self._opened_at == 0.0:
                return False
            if time.monotonic() - self._opened_at >= self.open_seconds:
                # Cool-down elapsed → half-open. Reset the counter so the
                # next call runs normally; a failure will re-open, a
                # success will fully close.
                self._opened_at = 0.0
                self._consec_failures = 0
                return False
            return True

    def reset(self) -> None:
        with self._lock:
            self._consec_failures = 0
            self._opened_at = 0.0

    def record_success(self) -> None:
        with self._lock:
            self._consec_failures = 0
            self._opened_at = 0.0

    def record_failure(self) -> None:
        with self._lock:
            self._consec_failures += 1
            if self._consec_failures >= self.failure_threshold:
                self._opened_at = time.monotonic()

    def snapshot(self) -> dict:
        with self._lock:
            open_remaining = 0.0
            if self._opened_at > 0.0:
                elapsed = time.monotonic() - self._opened_at
                open_remaining = max(0.0, self.open_seconds - elapsed)
            return {
                "name": self.name,
                "state": "open" if self._opened_at > 0.0 else "closed",
                "consec_failures": self._consec_failures,
                "open_remaining_seconds": open_remaining,
            }
