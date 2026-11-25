"""Test settings shared by every test file.

Many tests skip themselves when the database, Redis or an import is missing (so they can be run on a laptop
without a database). In CI that would hide a broken setup, so with NX_FAIL_ON_SKIP=1 a skipped test fails.
"""
import os

import pytest


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if os.environ.get("NX_FAIL_ON_SKIP") == "1" and report.skipped and not hasattr(report, "wasxfail"):
        report.outcome = "failed"
        report.longrepr = f"Skipped in CI, which is not allowed: {item.nodeid}"


@pytest.fixture(scope="session", autouse=True)
def _fresh_rate_limits():
    """Rate-limit counters live in Redis for 15 minutes. Clear the ones left by an earlier test run so the
    tests start from the same state every time (a fresh CI Redis is empty already)."""
    try:
        import redis

        r = redis.Redis.from_url(os.environ["REDIS_URL"])
        for key in r.scan_iter("LIMITS:*"):
            r.delete(key)
    except Exception:  # noqa: BLE001 — no Redis: the tests that need it report that themselves
        pass
    yield
