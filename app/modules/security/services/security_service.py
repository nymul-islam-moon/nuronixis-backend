"""N69 — login protection and the admin IP list.

Rules (agreed with the owner):
- Nobody is blocked for good. Every failed login (admin, page owner, docs) and
  every missing or rejected Turnstile check counts against the caller's IP and
  the account they tried. N failures (default 5, admin-editable) within 15
  minutes start a wait that grows with repeats: 15 min, 1 h, then 24 h (the
  steps reset after 24 h without one). 4×N failures from one IP across any
  accounts start an IP-wide wait. A successful login clears the count.
- 10 failures on one account from any IPs within an hour lock that account for
  30 minutes (attacks spread over many IPs).
- Admin IP list: while the lock is ON the admin area only answers IPs on the
  list (see app.core.ip_guard). Entries may expire. Listed IPs are never
  throttled, never account-locked and skip Turnstile.
- Every decision is written to the security log (kept 30 days).

The DB is the source of truth; Redis holds the fast copy the request
middleware reads.
"""
from __future__ import annotations

import logging
import time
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
ADMIN_LOCK_KEY = "security_admin_ip_lock"
DEFAULT_MAX_FAILED = 5
MAX_FAILED_RANGE = (3, 20)
IP_FAILED_FACTOR = 4          # failures from one IP across accounts = this × the per-account limit
ACCOUNT_MAX_FAILED = 10
EVENT_RETENTION_DAYS = 30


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
        raise HTTPException(status_code=422, detail=f"Failed attempts before a wait must be {lo}-{hi}.")
    repo.set_config(db, MAX_FAILED_KEY, str(value), "N69: failed logins from one IP on one account before it must wait")
    return value


def admin_lock_on(db: Session) -> bool:
    return repo.get_config(db, ADMIN_LOCK_KEY) == "1"


def set_admin_lock(db: Session, on: bool, caller_ip: str, by: str = "admin", check: bool = True) -> bool:
    """Turning the lock on is refused unless the caller's own IP is on the list —
    otherwise the person turning it on would lock themselves out."""
    if check and on and not is_allowed(db, caller_ip):
        raise HTTPException(status_code=409, detail="Add your own IP to the admin IP list first, or you would lock yourself out.")
    repo.set_config(db, ADMIN_LOCK_KEY, "1" if on else "0", "N69: admin area only for IPs on the admin IP list")
    store.set_lock(on)
    ip_guard.invalidate()
    _event(db, "lock_on" if on else "lock_off", {"ip": caller_ip}, None, f"by {by}")
    return on


# ── cache ──────────────────────────────────────────────────────────────────

def _expiry_ts(row: models.SecurityAllowedIp) -> int:
    return store.PERMANENT if row.expires_at is None else int((row.expires_at - datetime(1970, 1, 1)).total_seconds())


def rebuild_cache(db: Session) -> None:
    store.load({r.ip: _expiry_ts(r) for r in repo.allowed_entries(db)}, admin_lock_on(db))


def ensure_cache(db: Session) -> None:
    if store.is_ready() is False:
        rebuild_cache(db)


def is_allowed(db: Session, ip: str) -> bool:
    got = store.state()
    if got is not None and store.is_ready():
        return ip in got[1]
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


def _wait_text(seconds: int) -> str:
    if seconds >= 3600:
        hours = -(-seconds // 3600)
        return f"{hours} hour{'s' if hours != 1 else ''}"
    minutes = max(1, -(-seconds // 60))
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


def _wait_error(seconds: int) -> HTTPException:
    return HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                         detail=f"Too many failed attempts. Try again in {_wait_text(seconds)}.",
                         headers={"Retry-After": str(seconds)})


def before_login(db: Session, request: Request, kind: str, username: str, turnstile_token: str | None) -> None:
    """Refuse waiting IPs, locked accounts and failed human checks before the password is looked at."""
    facts = _facts(request)
    ensure_cache(db)
    trusted = is_allowed(db, facts["ip"])
    user = (username or "").strip().lower()
    if not trusted:
        wait = store.cooldown_left(facts["ip"], kind, user)
        if wait:
            _event(db, "wait_refused", facts, user, f"{kind}: still waiting ({_wait_text(wait)} left)")
            raise _wait_error(wait)
        if user and store.account_locked(kind, user):
            raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                                detail="Too many failed attempts on this account. Try again in 30 minutes.",
                                headers={"Retry-After": str(store.ACCOUNT_LOCK_S)})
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
    ip = facts["ip"]
    user = (username or "").strip().lower()
    if is_allowed(db, ip):
        _event(db, "login_failed", facts, user, f"{kind}: {reason} (listed IP, not counted)")
        return
    pair = store.pair_failure(ip, kind, user)
    from_ip = store.ip_failure(ip)
    limit = max_failed(db)
    _event(db, "login_failed", facts, user, f"{kind}: {reason} ({pair}/{limit})")
    if user and store.account_failure(kind, user) >= ACCOUNT_MAX_FAILED and not store.account_locked(kind, user):
        store.lock_account(kind, user)
        _event(db, "account_locked", facts, user, f"{kind}: {ACCOUNT_MAX_FAILED} failures within an hour — locked 30 min")
    if pair >= limit:
        wait = store.start_cooldown(ip, kind, user)
        _event(db, "cooldown", facts, user, f"{kind}: {pair} failed attempts — must wait {_wait_text(wait)}")
    elif from_ip >= limit * IP_FAILED_FACTOR:
        wait = store.start_cooldown(ip)
        _event(db, "cooldown", facts, user, f"{kind}: {from_ip} failed attempts across accounts — this IP must wait {_wait_text(wait)}")


def login_succeeded(request: Request, kind: str, username: str) -> None:
    store.clear_pair(client_ip(request), kind, (username or "").strip().lower())
    store.clear_account(kind, (username or "").strip().lower())


# ── admin IP list (admin + CLI) ────────────────────────────────────────────

def allow_ip(db: Session, ip: str, note: str | None = None, hours: int | None = None,
             by: str = "admin") -> models.SecurityAllowedIp:
    ip = ip.strip()
    row = repo.get_allowed_any(db, ip) or models.SecurityAllowedIp(ip=ip)
    row.note = (note or None) and note[:300]
    row.created_at = datetime.utcnow()
    row.expires_at = datetime.utcnow() + timedelta(hours=hours) if hours else None
    repo.save(db, row)
    store.add_allowed(ip, _expiry_ts(row))
    store.clear_ip_waits(ip)
    ip_guard.invalidate()   # this process sees the change at once (others within 5 s)
    when = f"for {hours} h" if hours else "permanently"
    _event(db, "ip_listed", {"ip": ip}, None, f"by {by} {when}" + (f": {note}" if note else ""))
    return row


def disallow_ip(db: Session, ip: str, by: str = "admin", caller_ip: str | None = None) -> bool:
    row = repo.get_allowed_any(db, ip)
    if caller_ip == ip and admin_lock_on(db):
        raise HTTPException(status_code=409, detail="That is your own IP and the admin lock is on — turn the lock off first.")
    store.remove_allowed(ip)
    ip_guard.invalidate()   # this process sees the change at once (others within 5 s)
    if row is None:
        return False
    repo.delete(db, row)
    _event(db, "ip_unlisted", {"ip": ip}, None, f"by {by}")
    return True


def allowed_dict(r: models.SecurityAllowedIp) -> dict:
    return {"ip": r.ip, "note": r.note, "created_at": r.created_at.isoformat() + "Z",
            "expires_at": (r.expires_at.isoformat() + "Z") if r.expires_at else None}


def event_dict(e: models.SecurityEvent) -> dict:
    return {"at": e.at.isoformat() + "Z", "kind": e.kind, "ip": e.ip, "country": e.country,
            "username": e.username, "path": e.path, "detail": e.detail}


def list_allowed(db: Session) -> list[dict]:
    return [allowed_dict(r) for r in repo.list_allowed(db)]


def list_events(db: Session, limit: int = 100, kind: str | None = None, ip: str | None = None) -> list[dict]:
    return [event_dict(e) for e in repo.list_events(db, min(max(limit, 1), 500), kind, ip)]


def access_status(db: Session, request: Request) -> dict:
    """What the frontend needs to decide whether to show the admin pages."""
    ensure_cache(db)
    return {"locked": admin_lock_on(db), "allowed": is_allowed(db, client_ip(request))}


def summary(db: Session, request: Request) -> dict:
    since = datetime.utcnow() - timedelta(hours=24)
    ip = client_ip(request)
    return {"listed_ips": len(repo.list_allowed(db)),
            "failed_logins_24h": repo.count_events_since(db, "login_failed", since),
            "waits_24h": repo.count_events_since(db, "cooldown", since),
            "max_failed_logins": max_failed(db),
            "admin_ip_lock": admin_lock_on(db),
            "your_ip": ip, "your_ip_listed": is_allowed(db, ip)}


def prune(db: Session) -> int:
    repo.prune_expired_allowed(db)
    return repo.prune_events(db, datetime.utcnow() - timedelta(days=EVENT_RETENTION_DAYS))
