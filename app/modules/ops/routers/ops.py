"""System Monitor read API — /api/ops/* (N50, reworked in N64).

Every endpoint is GET-only. Who may call:
  - the admin JWT (admin panel) — the system endpoints only;
  - an access token (`Authorization: Bearer nxops_…`) with scope **system**:
    the system endpoints, on its own;
  - an access token with scope **messages** PLUS a conversation grant
    (`X-Conversation-Grant: nxcg_…`): only the conversations the grant names.
Tokens expire in hours. Every token call is audited (including the grant);
failed attempts count against the per-IP LOGIN_RATE_LIMIT.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from limits import parse
from slowapi.util import get_remote_address
from sqlalchemy.orm import Session

from app import models
from app.core import auth, log_portal
from app.core.api_response import ok
from app.core.database import get_db
from app.core.rate_limiting import LOGIN_RATE_LIMIT, limiter
from app.modules.ops.repositories import ops_repo
from app.modules.ops.services import (
    error_tracker, grant_service, health_service, log_reader, message_share, token_service, worker_monitor,
)

# Every ERROR log record of this process now also lands in the grouped
# error tracker (the worker registers the same sink in worker_settings).
log_portal.set_error_sink(error_tracker.record)

router = APIRouter(prefix="/api/ops", tags=["ops"])

_bearer = HTTPBearer(auto_error=False, scheme_name="OpsBearer",
                     description="Admin JWT or an access token (nxops_…)")
_failed_limit = parse(LOGIN_RATE_LIMIT)
_NAMESPACE = "ops-auth-failed"


@dataclass
class OpsCaller:
    kind: str                                    # "admin" | "token"
    name: str
    scope: str                                   # "admin" | "system" | "messages" | "tester"
    grant: models.OpsConversationGrant | None = None
    token_id: uuid.UUID | None = None


def _count_failed_attempt_ip(ip: str) -> None:
    limiter.limiter.hit(_failed_limit, _NAMESPACE, ip)


def ops_reader(request: Request,
               credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
               grant_token: str | None = Header(None, alias=grant_service.GRANT_HEADER),
               db: Session = Depends(get_db)) -> OpsCaller:
    """Who is calling. Checks the access token (or admin JWT) and, when sent,
    the conversation grant. What they may *do* is decided by system_reader /
    messages_reader below."""
    ip = get_remote_address(request)
    if not limiter.limiter.test(_failed_limit, _NAMESPACE, ip):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                            detail="Too many failed attempts. Try again later.")
    if credentials is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    raw = credentials.credentials
    if token_service.looks_like_token(raw):
        token = token_service.authenticate(db, raw, ip)
        if token is None:
            _count_failed_attempt_ip(ip)
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                                detail="Invalid, expired or revoked access token.")
        grant = None
        if grant_token:
            grant = grant_service.authenticate(db, grant_token, ip, token)
            if grant is None:
                _count_failed_attempt_ip(ip)
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                                    detail="Invalid, expired or revoked conversation grant.")
        token_service.log_access(db, token.id, request.url.path, ip, grant.id if grant else None)
        return OpsCaller("token", token.name, token.scope, grant, token.id)
    try:
        admin = auth.admin_from_query_token(db, raw)
    except HTTPException:
        _count_failed_attempt_ip(ip)
        raise
    return OpsCaller("admin", admin.email, "admin")


def system_reader(caller: OpsCaller = Depends(ops_reader)) -> OpsCaller:
    """System endpoints: the admin, or an access token with scope "system"."""
    if caller.kind == "token" and caller.scope != "system":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail=f"This access token has the '{caller.scope}' scope. Use a System token to read the system.")
    return caller


def messages_reader(caller: OpsCaller = Depends(ops_reader)) -> OpsCaller:
    """Message endpoints: an access token with scope "messages" AND a valid grant."""
    if caller.kind != "token" or caller.scope != "messages":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Messages need a Messages access token together with a conversation grant.")
    if caller.grant is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail=f"Send the conversation grant in the {grant_service.GRANT_HEADER} header.")
    return caller


_READER = Depends(ops_reader)
_SYSTEM = Depends(system_reader)
_MESSAGES = Depends(messages_reader)


_SYSTEM_ENDPOINTS = {
    "GET /api/ops/report": "everything in one call (health, metrics, storage, errors, recent problems)",
    "GET /api/ops/health": "green / yellow / red per component",
    "GET /api/ops/metrics": "cpu, memory, disk, API request + 5xx rate",
    "GET /api/ops/workers": "live worker monitor: busy / free slots, running jobs, queue wait",
    "GET /api/ops/version": "running commits",
    "GET /api/ops/storage": "disk breakdown, log budget, cleanup state",
    "GET /api/ops/logs": "source=all|backend,worker,nginx,frontend level= q= rid= since_minutes= limit=",
    "GET /api/ops/errors": "grouped errors; source= hours= limit=",
    "GET /api/ops/errors/{id}": "one error with traceback",
}
_TESTER_ENDPOINTS = {
    "GET /api/ops/tester/pages": "q= find a page by name to get its id",
    "POST /api/ops/tester/ask": "{page_id, message, conversation_id?, reset?} run one message as a test customer; "
                                "returns the reply and the step-by-step trace. Nothing is sent to Meta.",
}
_MESSAGE_ENDPOINTS = {
    "GET /api/ops/messages": f"the conversations this grant allows (send the {grant_service.GRANT_HEADER} header too)",
    "GET /api/ops/messages/{mid}": "one conversation: the customer's message and the bot's reply, phone numbers and "
                                   "payment ids masked; add ?logs=1 for the system log lines of that message",
}


@router.get("")
def index(caller: OpsCaller = _READER):
    """What this API offers this caller — a starting point for a token holder."""
    if caller.kind == "token" and caller.scope == "messages":
        endpoints = _MESSAGE_ENDPOINTS
    elif caller.kind == "token" and caller.scope == "tester":
        endpoints = _TESTER_ENDPOINTS
    else:
        endpoints = _SYSTEM_ENDPOINTS
    return ok({
        "caller": {"kind": caller.kind, "name": caller.name, "scope": caller.scope,
                   "grant": bool(caller.grant)},
        "endpoints": endpoints,
    }, "System Monitor API.")


@router.get("/health")
async def get_health(caller: OpsCaller = _SYSTEM, db: Session = Depends(get_db)):
    return ok(await health_service.health(db), "Health checked.")


@router.get("/metrics")
def get_metrics(caller: OpsCaller = _SYSTEM):
    return ok(health_service.metrics(), "Metrics collected.")


@router.get("/workers")
async def get_workers(caller: OpsCaller = _SYSTEM, db: Session = Depends(get_db)):
    return ok(await worker_monitor.snapshot(db), "Worker monitor.")


@router.get("/version")
def get_version(caller: OpsCaller = _SYSTEM):
    return ok(health_service.version(), "Version info.")


@router.get("/storage")
def get_storage(caller: OpsCaller = _SYSTEM, db: Session = Depends(get_db)):
    return ok(health_service.storage(db), "Storage info.")


@router.get("/report")
async def get_report(caller: OpsCaller = _SYSTEM, db: Session = Depends(get_db)):
    return ok(await health_service.report(db), "System report.")


@router.get("/logs")
def get_logs(source: str = "all", level: str | None = None, q: str | None = None,
             rid: str | None = None, since_minutes: int = Query(60, ge=1, le=24 * 60),
             limit: int = Query(200, ge=1, le=log_reader.MAX_LIMIT),
             caller: OpsCaller = _SYSTEM):
    sources = list(log_portal.SOURCES) if source == "all" else [s.strip() for s in source.split(",")]
    unknown = [s for s in sources if s not in log_portal.SOURCES]
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown source: {', '.join(unknown)}")
    items = log_reader.read_logs(sources=sources, level=level, q=q, rid=rid,
                                 since_minutes=since_minutes, limit=limit)
    return ok({"items": items, "count": len(items)}, "Logs read.")


@router.get("/errors")
def get_errors(source: str | None = None, hours: int = Query(168, ge=1, le=24 * 7),
               limit: int = Query(100, ge=1, le=500),
               caller: OpsCaller = _SYSTEM, db: Session = Depends(get_db)):
    rows = ops_repo.list_errors(db, source=source, since=datetime.utcnow() - timedelta(hours=hours), limit=limit)
    items = [error_tracker.to_dict(r) for r in rows]
    return ok({"items": items, "count": len(items)}, "Errors listed.")


@router.get("/errors/{error_id}")
def get_error(error_id: uuid.UUID, caller: OpsCaller = _SYSTEM, db: Session = Depends(get_db)):
    row = ops_repo.get_error(db, error_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Error not found.")
    return ok(error_tracker.to_dict(row, with_trace=True), "Error details.")


def _count_failed_attempt(request: Request) -> None:
    _count_failed_attempt_ip(get_remote_address(request))


@router.get("/messages")
def list_messages(caller: OpsCaller = _MESSAGES, db: Session = Depends(get_db)):
    """The conversations this grant allows — ids and times only; open one to read it."""
    items = message_share.list_for_grant(db, caller.grant)
    return ok({"items": items, "count": len(items),
               "expires_at": grant_service.to_dict(db, caller.grant)["expires_at"]},
              "Granted conversations.")


@router.get("/messages/{mid}")
def get_message(mid: str, request: Request, logs: bool = Query(False),
                caller: OpsCaller = _MESSAGES, db: Session = Depends(get_db)):
    """One granted conversation (the customer's message + the bot's reply),
    masked. A conversation outside the grant is refused and counts as a failed
    attempt (same IP lock as bad tokens)."""
    try:
        result = message_share.read(db, caller.grant, mid, include_logs=logs)
    except message_share.ConversationGone:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="This conversation is no longer in the message log "
                                   "(only today and yesterday are kept).")
    if result is None:
        _count_failed_attempt(request)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="That conversation is not part of this grant.")
    return ok(result, "Conversation (phone numbers and payment ids masked).")
