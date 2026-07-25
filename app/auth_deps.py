"""Admin dependency shim.

Single-operator system: there is exactly one admin (seeded from `.env`), and
there are no roles. Admin endpoints depend on `auth.get_current_admin` directly.
This module is intentionally kept as a stable import target in case future
role logic is reintroduced.
"""
