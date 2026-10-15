"""N68 — brute-force protection.

Rules (agreed with the owner):
- Every failed login (admin, page owner, docs) and every missing or rejected
  Turnstile check counts against the caller's IP. The Nth failure
  (MAX_FAILED, default 5, admin-editable) blocks the IP **permanently** — it
  stays blocked until an admin unblocks it. A successful login resets the count.
- 10 failures on one account from any IPs within an hour lock that account for
  30 minutes (attacks spread over many IPs).
- Allowlisted IPs are never blocked, never account-locked and skip Turnstile.
- Every decision is written to the security log (kept 30 days).

The DB is the source of truth; Redis holds the fast copy the request
middleware (app.core.ip_guard) reads.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from fastapi import HTTPException, Request, status
from sqlalchemy.orm import Session

from app import models
from app.core import ip_guard
from app.integrations import ip_guard_store as store
from app.integrations import turnstile
from app.modules.security.repositories import security_repo as repo

logger = logging.getLogger("app.security")

MAX_FAILED_KEY = "security_max_failed_logins"
DEFAULT_MAX_FAILED = 5
MAX_FAILED_RANGE = (3, 20)
ACCOUNT_MAX_FAILED = 10
EVENT_RETENTION_DAYS = 30

BLOCKED_MESSAGE = ("Access from your network has been blocked because of repeated failed sign-in "
                   "attempts. Contact the administrator to unblock it.")


# ── request facts ──────────────────────────────────────────────────────────

def client_ip(request: Request) -> str:
    """The visitor's IP. uvicorn --proxy-headers sets request.client from the
    X-Forwarded-For nginx writes (nginx only trusts Cloudflare's header from
    Cloudflare's own addresses)."""
    return (request.client.host if request.client else "") or "unknown"


def _facts(request: Request) -> dict:
    return {
        "ip": client_ip(request),
        "country": (request.headers.get("cf-ipcountry") or "")[:8] or None,
        "path": request.url.path[:200],
    }


# ── settings ───────────────────────────────────────────────────────────────

def max_failed(db: Session) -> int:
    try:
        return int(repo.get_config(db, MAX_FAILED_KEY) or DEFAULT_MAX_FAILED)
    except ValueError:
        return DEFAULT_MAX_FAILED


def set_max_failed(db: Session, value: int) -> int:
    lo, hi = MAX_FAILED_RANGE
    if not lo <= value <= hi:
        raise HTTPException(status_code=422, detail=f"Failed attempts before block must be {lo}-{hi}.")
    repo.set_config(db, MAX_FAILED_KEY, str(value), "N68: failed logins from one IP before it is blocked")
    return value


# ── cache ──────────────────────────────────────────────────────────────────

def rebuild_cache(db: Session) -> None:
    store.load(repo.blocked_ips(db), repo.allowed_ips(db))


def ensure_cache(db: Session) -> None:
    if store.is_ready() is False:
        rebuild_cache(db)


def is_allowed(db: Session, ip: str) -> bool:
    cached = store.members()
    if cached is not None and store.is_ready():
        return ip in cached[1]
    return repo.get_allowed(db, ip) is not None


# ── login guard (used by the login routes) ─────────────────────────────────

def _event(db: Session, kind: str, facts: dict, username: str | None = None, detail: str | None = None) -> None:
    try:
        repo.add_event(db, kind=kind, ip=facts.get("ip"), country=facts.get("country"),
                       path=facts.get("path"), username=(username or None) and username[:200],
                       detail=(detail or None) and detail[:300])
    except Exception as exc:  # noqa: BLE001 — logging must never break a login
        db.rollback()
        logger.error("security event not stored (%s)", type(exc).__name__)


def before_login(db: Session, request: Request, kind: str, username: str, turnstile_token: str | None) -> None:
    """Refuse locked accounts and failed human checks before the password is looked at."""
    facts = _facts(request)
    ensure_cache(db)
    trusted = is_allowed(db, facts["ip"])
    user = (username or "").strip().lower()
    if not trusted and user and store.account_locked(kind, user):
        # still brute force: counts against the IP like any failed sign-in
        login_failed(db, request, kind, username, reason="tried a locked account")
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                            detail="Too many failed attempts on this account. Try again in 30 minutes.")
    if trusted or not turnstile.enabled():
        return
    try:
        ok = turnstile.verify(turnstile_token, facts["ip"])
    except turnstile.TurnstileUnavailable:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="The human check is unavailable right now. Please try again in a minute.")
    if not ok:
        login_failed(db, request, kind, username, reason="human check failed")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Please complete the human check and try again.")


def login_failed(db: Session, request: Request, kind: str, username: str, reason: str = "wrong credentials") -> None:
    facts = _facts(request)
    user = (username or "").strip().lower()
    if is_allowed(db, facts["ip"]):
        _event(db, "login_failed", facts, user, f"{kind}: {reason} (allowlisted IP, not counted)")
        return
    count = store.ip_failure(facts["ip"])
    if not count:   # Redis down — count from the log instead
        count = len(repo.list_events(db, 50, kind="login_failed", ip=facts["ip"])) + 1
    limit = max_failed(db)
    _event(db, "login_failed", facts, user, f"{kind}: {reason} ({count}/{limit})")
    if user and store.account_failure(kind, user) >= ACCOUNT_MAX_FAILED and not store.account_locked(kind, user):
        store.lock_account(kind, user)
        _event(db, "account_locked", facts, user, f"{kind}: {ACCOUNT_MAX_FAILED} failures within an hour — locked 30 min")
    if count >= limit:
        block_ip(db, facts["ip"], reason=f"{count} failed sign-in attempts ({kind})", source="auto",
                 attempts=count, country=facts["country"], path=facts["path"],
                 user_agent=request.headers.get("user-agent"), username=user)


def login_succeeded(request: Request, kind: str, username: str) -> None:
    store.clear_ip(client_ip(request))
    store.clear_account(kind, (username or "").strip().lower())


# ── block list / allowlist (admin + CLI) ───────────────────────────────────

def block_ip(db: Session, ip: str, reason: str, source: str = "admin", attempts: int = 0,
             country: str | None = None, path: str | None = None, user_agent: str | None = None,
             username: str | None = None, note: str | None = None) -> models.SecurityBlockedIp:
    ip = ip.strip()
    if repo.get_allowed(db, ip):
        raise HTTPException(status_code=409, detail="That IP is on the allowlist. Remove it from the allowlist first.")
    row = repo.get_blocked(db, ip) or models.SecurityBlockedIp(ip=ip)
    row.reason, row.source, row.failed_attempts = reason[:200], source, attempts
    row.country, row.last_path = country, (path or None) and path[:200]
    row.user_agent, row.last_username = (user_agent or None) and user_agent[:300], (username or None) and username[:200]
    row.note, row.blocked_at = (note or None) and note[:300], datetime.utcnow()
    repo.save(db, row)
    store.set_member(store.BLOCKED, ip, True)
    ip_guard.invalidate()   # this process sees the change at once (others within 5 s)
    _event(db, "blocked", {"ip": ip, "country": country, "path": path}, username, f"{source}: {reason}")
    logger.warning("IP blocked ip=%s source=%s reason=%s", ip, source, reason)
    return row


def unblock_ip(db: Session, ip: str, by: str = "admin") -> bool:
    row = repo.get_blocked(db, ip)
    store.set_member(store.BLOCKED, ip, False)
    ip_guard.invalidate()   # this process sees the change at once (others within 5 s)
    store.clear_ip(ip)
    if row is None:
        return False
    repo.delete(db, row)
    _event(db, "unblocked", {"ip": ip}, None, f"by {by}")
    logger.info("IP unblocked ip=%s by=%s", ip, by)
    return True


def allow_ip(db: Session, ip: str, note: str | None = None, by: str = "admin") -> models.SecurityAllowedIp:
    ip = ip.strip()
    unblock_ip(db, ip, by=by)
    row = repo.get_allowed(db, ip) or models.SecurityAllowedIp(ip=ip)
    row.note = (note or None) and note[:300]
    repo.save(db, row)
    store.set_member(store.ALLOWED, ip, True)
    ip_guard.invalidate()   # this process sees the change at once (others within 5 s)
    _event(db, "allowlisted", {"ip": ip}, None, f"by {by}" + (f": {note}" if note else ""))
    return row


def disallow_ip(db: Session, ip: str, by: str = "admin") -> bool:
    row = repo.get_allowed(db, ip)
    store.set_member(store.ALLOWED, ip, False)
    ip_guard.invalidate()   # this process sees the change at once (others within 5 s)
    if row is None:
        return False
    repo.delete(db, row)
    _event(db, "allowlist_removed", {"ip": ip}, None, f"by {by}")
    return True


def blocked_dict(r: models.SecurityBlockedIp) -> dict:
    return {"ip": r.ip, "reason": r.reason, "source": r.source, "failed_attempts": r.failed_attempts,
            "country": r.country, "last_path": r.last_path, "user_agent": r.user_agent,
            "last_username": r.last_username, "note": r.note, "blocked_at": r.blocked_at.isoformat() + "Z"}


def allowed_dict(r: models.SecurityAllowedIp) -> dict:
    return {"ip": r.ip, "note": r.note, "created_at": r.created_at.isoformat() + "Z"}


def event_dict(e: models.SecurityEvent) -> dict:
    return {"at": e.at.isoformat() + "Z", "kind": e.kind, "ip": e.ip, "country": e.country,
            "username": e.username, "path": e.path, "detail": e.detail}


def list_blocked(db: Session) -> list[dict]:
    return [blocked_dict(r) for r in repo.list_blocked(db)]


def list_allowed(db: Session) -> list[dict]:
    return [allowed_dict(r) for r in repo.list_allowed(db)]


def list_events(db: Session, limit: int = 100, kind: str | None = None, ip: str | None = None) -> list[dict]:
    return [event_dict(e) for e in repo.list_events(db, min(max(limit, 1), 500), kind, ip)]


def summary(db: Session) -> dict:
    since = datetime.utcnow() - timedelta(hours=24)
    return {"blocked": len(repo.blocked_ips(db)), "allowlisted": len(repo.allowed_ips(db)),
            "failed_logins_24h": repo.count_events_since(db, "login_failed", since),
            "blocks_24h": repo.count_events_since(db, "blocked", since),
            "max_failed_logins": max_failed(db)}


def prune(db: Session) -> int:
    return repo.prune_events(db, datetime.utcnow() - timedelta(days=EVENT_RETENTION_DAYS))
