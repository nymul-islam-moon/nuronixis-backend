"""System Monitor read API — /api/ops/* (N50).

Every endpoint is GET-only and needs the admin login (the System Monitor in the
admin panel) or a QA access token. Tester tokens (`Authorization: Bearer nxops_…`, scope
"tester") are for the Bot Tester only (/api/ops/tester/*) and cannot read anything here.
Every token call is audited; failed attempts count against the per-IP
LOGIN_RATE_LIMIT.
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
from app.core.api_response import ok, paginated
from app.core.list_query import ListParams, list_params
from app.core.database import get_db
from app.core.rate_limiting import LOGIN_RATE_LIMIT, limiter
from app.modules.ops.repositories import ops_repo
from app.modules.ops.services import (
    error_tracker, health_service, log_reader, token_service, worker_monitor,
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
    scope: str                                   # "admin" | "tester"
    token_id: uuid.UUID | None = None
    page_id: uuid.UUID | None = None             # a tester token is bound to one Page


def _count_failed_attempt_ip(ip: str) -> None:
    limiter.limiter.hit(_failed_limit, _NAMESPACE, ip)


def ops_reader(request: Request,
               credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
               db: Session = Depends(get_db)) -> OpsCaller:
    """Who is calling: a tester access token or the admin JWT. What they may *do*
    is decided by system_reader here and tester_caller in the tester router."""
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
        token_service.log_access(db, token.id, request.url.path, ip)
        return OpsCaller("token", token.name, token.scope, token.id, token.page_id)
    try:
        admin = auth.admin_from_query_token(db, raw)
    except HTTPException:
        _count_failed_attempt_ip(ip)
        raise
    return OpsCaller("admin", admin.email, "admin")


def system_reader(caller: OpsCaller = Depends(ops_reader)) -> OpsCaller:
    """System endpoints: the admin login, or a QA access token (read-only, redacted logs). A tester token is for the Bot Tester only."""
    if caller.kind == "token" and caller.scope != "qa":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="A tester token is for the Bot Tester only. The System Monitor needs the admin login or a QA token.")
    return caller


_READER = Depends(ops_reader)
_SYSTEM = Depends(system_reader)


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
    "GET /api/ops/tester/pages": "your Page (a token is bound to one Page): id, live products, whether test orders are on",
    "GET /api/ops/tester/products": "what the Page sells: name, category, price, discount, availability (never stock)",
    "POST /api/ops/tester/ask": "{message, conversation_id?, reset?} one message as a test customer; reply + step trace + AI cost",
    "POST /api/ops/tester/scenario": "{messages[<=20], conversation_id?, background?} a whole conversation; use background=true to get the run id at once and read the transcript from GET /runs/{id} (the proxy cuts long requests). Send a normal User-Agent: the default Python one is blocked by Cloudflare.",
    "POST /api/ops/tester/approve": "{order_code} confirm a TEST customer's order; returns the customer's confirmation message",
    "POST /api/ops/tester/load": "{customers<=200, concurrency, ramp_seconds, script?, max_cost_usd?, confirm} load test; "
                                 "confirm=false returns the plan and price, confirm=true starts it",
    "GET /api/ops/tester/runs": "saved runs of your Page, newest first",
    "GET /api/ops/tester/runs/{id}": "one run with its report: counts, latency p50/p95/p99, cost by model and step, issues",
    "POST /api/ops/tester/runs/{id}/stop": "stop a running load test",
}


@router.get("")
def index(caller: OpsCaller = _READER):
    """What this API offers this caller — a starting point for a token holder."""
    endpoints = _TESTER_ENDPOINTS if caller.kind == "token" else _SYSTEM_ENDPOINTS
    return ok({
        "caller": {"kind": caller.kind, "name": caller.name, "scope": caller.scope},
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
def get_errors(params: ListParams = Depends(list_params), source: str | None = None,
               hours: int = Query(168, ge=1, le=24 * 7),
               caller: OpsCaller = _SYSTEM, db: Session = Depends(get_db)):
    """One page of error groups: ?offset&limit&q&sort&order&source&hours."""
    rows, total = ops_repo.list_errors_page(db, params, source=source, since=datetime.utcnow() - timedelta(hours=hours))
    items = [error_tracker.to_dict(r) for r in rows]
    return paginated(items, total, params.offset, params.limit, "Errors listed.")


@router.get("/errors/{error_id}")
def get_error(error_id: uuid.UUID, caller: OpsCaller = _SYSTEM, db: Session = Depends(get_db)):
    row = ops_repo.get_error(db, error_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Error not found.")
    return ok(error_tracker.to_dict(row, with_trace=True), "Error details.")
