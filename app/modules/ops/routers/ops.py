"""System Monitor read API — /api/ops/* (N50).

Every endpoint is GET-only and accepts EITHER the admin JWT (admin panel)
OR a read-only access token (`Authorization: Bearer nxops_…`) created in
Admin → System Monitor → Access Tokens. Token calls are audited; failed
attempts count against the per-IP LOGIN_RATE_LIMIT. Page messages need a
token with "can read page messages".
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from limits import parse
from slowapi.util import get_remote_address
from sqlalchemy.orm import Session

from app.core import auth, log_portal
from app.core.api_response import ok
from app.core.database import get_db
from app.core.rate_limiting import LOGIN_RATE_LIMIT, limiter
from app.modules.ops.repositories import ops_repo
from app.modules.ops.services import (
    conversation_share, error_tracker, health_service, log_reader, token_service, worker_monitor,
)

# Every ERROR log record of this process now also lands in the grouped
# error tracker (the worker registers the same sink in worker_settings).
log_portal.set_error_sink(error_tracker.record)

router = APIRouter(prefix="/api/ops", tags=["ops"])

_bearer = HTTPBearer(auto_error=False, scheme_name="OpsBearer",
                     description="Admin JWT or a read-only access token (nxops_…)")
_failed_limit = parse(LOGIN_RATE_LIMIT)
_NAMESPACE = "ops-auth-failed"


@dataclass
class OpsCaller:
    kind: str                # "admin" | "token"
    name: str
    can_open_conversations: bool


def ops_reader(request: Request,
               credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
               db: Session = Depends(get_db)) -> OpsCaller:
    ip = get_remote_address(request)
    if not limiter.limiter.test(_failed_limit, _NAMESPACE, ip):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                            detail="Too many failed attempts. Try again later.")
    if credentials is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    raw = credentials.credentials
    if token_service.looks_like_token(raw):
        token = token_service.authenticate(db, raw, request.url.path, ip)
        if token is None:
            limiter.limiter.hit(_failed_limit, _NAMESPACE, ip)
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                                detail="Invalid, expired or revoked access token.")
        return OpsCaller("token", token.name, token.can_open_conversations)
    try:
        admin = auth.admin_from_query_token(db, raw)
    except HTTPException:
        limiter.limiter.hit(_failed_limit, _NAMESPACE, ip)
        raise
    return OpsCaller("admin", admin.email, True)


_READER = Depends(ops_reader)


@router.get("")
def index(caller: OpsCaller = _READER):
    """What this API offers — a starting point for a token holder."""
    return ok({
        "caller": {"kind": caller.kind, "name": caller.name, "can_open_conversations": caller.can_open_conversations},
        "endpoints": {
            "GET /api/ops/report": "everything in one call (health, metrics, storage, errors, recent problems)",
            "GET /api/ops/health": "green / yellow / red per component",
            "GET /api/ops/metrics": "cpu, memory, disk, API request + 5xx rate",
            "GET /api/ops/workers": "live worker monitor: busy / free slots, running jobs, queue wait",
            "GET /api/ops/version": "running commits",
            "GET /api/ops/storage": "disk breakdown, log budget, cleanup state",
            "GET /api/ops/logs": "source=all|backend,worker,nginx,frontend level= q= rid= since_minutes= limit=",
            "GET /api/ops/errors": "grouped errors; source= hours= limit=",
            "GET /api/ops/errors/{id}": "one error with traceback",
            "GET /api/ops/conversations/{code}": "one conversation, opened with its code (token needs 'conversations by code'); phone numbers and payment ids are masked",
        },
    }, "System Monitor API.")


@router.get("/health")
async def get_health(caller: OpsCaller = _READER, db: Session = Depends(get_db)):
    return ok(await health_service.health(db), "Health checked.")


@router.get("/metrics")
def get_metrics(caller: OpsCaller = _READER):
    return ok(health_service.metrics(), "Metrics collected.")


@router.get("/workers")
async def get_workers(caller: OpsCaller = _READER, db: Session = Depends(get_db)):
    return ok(await worker_monitor.snapshot(db), "Worker monitor.")


@router.get("/version")
def get_version(caller: OpsCaller = _READER):
    return ok(health_service.version(), "Version info.")


@router.get("/storage")
def get_storage(caller: OpsCaller = _READER, db: Session = Depends(get_db)):
    return ok(health_service.storage(db), "Storage info.")


@router.get("/report")
async def get_report(caller: OpsCaller = _READER, db: Session = Depends(get_db)):
    return ok(await health_service.report(db), "System report.")


@router.get("/logs")
def get_logs(source: str = "all", level: str | None = None, q: str | None = None,
             rid: str | None = None, since_minutes: int = Query(60, ge=1, le=24 * 60),
             limit: int = Query(200, ge=1, le=log_reader.MAX_LIMIT),
             caller: OpsCaller = _READER):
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
               caller: OpsCaller = _READER, db: Session = Depends(get_db)):
    rows = ops_repo.list_errors(db, source=source, since=datetime.utcnow() - timedelta(hours=hours), limit=limit)
    items = [error_tracker.to_dict(r) for r in rows]
    return ok({"items": items, "count": len(items)}, "Errors listed.")


@router.get("/errors/{error_id}")
def get_error(error_id: uuid.UUID, caller: OpsCaller = _READER, db: Session = Depends(get_db)):
    row = ops_repo.get_error(db, error_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Error not found.")
    return ok(error_tracker.to_dict(row, with_trace=True), "Error details.")


def _count_failed_attempt(request: Request) -> None:
    limiter.limiter.hit(_failed_limit, _NAMESPACE, get_remote_address(request))


@router.get("/conversations/{code}")
def get_conversation(code: str, request: Request, offset: int = Query(0, ge=0),
                     limit: int = Query(500, ge=1, le=2000),
                     caller: OpsCaller = _READER, db: Session = Depends(get_db)):
    """One conversation by its code (copied from Admin -> Conversation Logs).
    No listing exists: a token can only open what it has been given. A wrong
    or expired code counts as a failed attempt (same IP lock as bad tokens)."""
    if not caller.can_open_conversations:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="This access token cannot open conversations.")
    result = conversation_share.read(db, code, offset=offset, limit=limit)
    if result is None:
        _count_failed_attempt(request)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="Conversation not found or expired.")
    return ok(result, "Conversation (phone numbers and payment ids masked).")
