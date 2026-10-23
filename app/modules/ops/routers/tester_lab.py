"""Test Lab API — load tests, saved runs and their reports (/api/ops/tester/*).

Same callers as the Bot Tester: the admin login, or a tester token bound to one Page. A bound token
only ever sees the runs of its own Page. The raw log of a run is a one-time download for the admin
(see admin_ops); nothing here returns customer data — every conversation is a test customer's.
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.core.api_response import ok
from app.core.database import get_db
from app.core.rate_limiting import limiter
from app.modules.ops.repositories import tester_run_repo
from app.modules.ops.routers.ops import OpsCaller
from app.modules.ops.routers.tester import resolve_page, tester_caller
from app.modules.ops.services import test_lab, token_service, tester_budget

router = APIRouter(prefix="/api/ops/tester", tags=["ops:tester"])

_MAX_MESSAGE_CHARS = 500


class LoadBody(BaseModel):
    page_id: uuid.UUID | None = None
    customers: int = Field(default=20, ge=1, le=test_lab.MAX_CUSTOMERS)
    concurrency: int = Field(default=20, ge=1, le=test_lab.MAX_CONCURRENCY)
    ramp_seconds: int = Field(default=10, ge=0, le=test_lab.MAX_RAMP_SECONDS)
    script: list[str] | None = Field(default=None, max_length=test_lab.MAX_SCRIPT_MESSAGES)
    max_cost_usd: float | None = Field(default=None, gt=0, le=50)
    confirm: bool = False

    @field_validator("script")
    @classmethod
    def _clean(cls, v):
        if v is None:
            return v
        out = [m.strip() for m in v]
        if not out or any(not m or len(m) > _MAX_MESSAGE_CHARS for m in out):
            raise ValueError(f"script needs 1-{test_lab.MAX_SCRIPT_MESSAGES} messages of 1-{_MAX_MESSAGE_CHARS} characters")
        return out


def _own_run(db: Session, caller: OpsCaller, run_id: uuid.UUID):
    test_lab.purge_expired(db)
    run = tester_run_repo.get(db, run_id)
    bound = caller.page_id if caller.kind == "token" else None
    if run is None or (bound is not None and run.page_id != bound):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found.")
    return run


@router.post("/load")
@limiter.limit("10/hour")
async def start_load(request: Request, body: LoadBody, caller: OpsCaller = Depends(tester_caller),
                     db: Session = Depends(get_db)):
    """Simulate many customers at once on the test Page. The first call (confirm=false) only returns the
    estimated AI price; send the same body with confirm=true to start. The run stops by itself at its cost
    limit, when errors climb, or when the daily test budget is used up. Poll GET /runs/{id} for the report."""
    page = resolve_page(db, caller, body.page_id)
    script = body.script or test_lab.DEFAULT_SCRIPT
    if body.customers * len(script) > test_lab.MAX_TOTAL_MESSAGES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail=f"At most {test_lab.MAX_TOTAL_MESSAGES} messages per run (customers × script).")
    est = test_lab.estimate(db, page.id, body.customers, script)
    max_cost = body.max_cost_usd or est["suggested_max_cost_usd"]
    plan = {**est, "script": script, "concurrency": body.concurrency, "ramp_seconds": body.ramp_seconds,
            "max_cost_usd": max_cost, "daily_budget_left_usd": round(tester_budget.remaining(), 4)}
    if not body.confirm:
        return ok({"confirmed": False, "plan": plan},
                  "Nothing started. Check the plan and price, then send the same request with confirm=true.")
    if tester_budget.remaining() <= 0:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                            detail="The Bot Tester's daily AI budget is used up. Try again tomorrow.")
    if caller.kind == "token" and caller.token_id is not None and not token_service.use_call(db, caller.token_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="This token has used all of its calls. Create a new one.")
    run = test_lab.start_load(db, page, caller.token_id if caller.kind == "token" else None,
                              customers=body.customers, concurrency=body.concurrency, ramp_seconds=body.ramp_seconds,
                              script=script, max_cost_usd=max_cost,
                              spent_fn=tester_budget.spent_today, add_fn=tester_budget.add_cost)
    return ok({"confirmed": True, "plan": plan, "run": test_lab.run_to_dict(run)}, "Load test started.")


@router.get("/runs")
def list_runs(page_id: uuid.UUID | None = None, limit: int = Query(20, ge=1, le=100),
              caller: OpsCaller = Depends(tester_caller), db: Session = Depends(get_db)):
    test_lab.purge_expired(db)
    bound = caller.page_id if caller.kind == "token" else None
    runs = tester_run_repo.list_recent(db, bound or page_id, limit)
    return ok({"items": [test_lab.run_to_dict(r) for r in runs], "count": len(runs)}, "Runs listed.")


@router.get("/runs/{run_id}")
def get_run(run_id: uuid.UUID, caller: OpsCaller = Depends(tester_caller), db: Session = Depends(get_db)):
    return ok(test_lab.run_to_dict(_own_run(db, caller, run_id)), "Run.")


@router.post("/runs/{run_id}/stop")
def stop_run(run_id: uuid.UUID, caller: OpsCaller = Depends(tester_caller), db: Session = Depends(get_db)):
    run = _own_run(db, caller, run_id)
    stopping = test_lab.request_stop(run.id)
    return ok({"id": str(run.id), "stopping": stopping},
              "Stopping after the current messages." if stopping else "This run is not running.")
