"""Bot Tester API — /api/ops/tester/* .

Runs one message through the real Messenger pipeline as a test customer, with no
Meta connection and no real customer involved (see bot/services/tester_context).

Who may call: the admin JWT, or an access token with scope **tester**. A tester
token can do nothing else on /api/ops, and no other scope can call these.
Every token call is audited (ops_reader) and counted against the token's
optional call limit; a per-minute rate limit and a daily AI-spend cap apply.
The response holds the reply, the trace and the AI cost — never customer data.
"""
from __future__ import annotations

import os
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.core.api_response import ok
from app.core.database import get_db
from app.core.rate_limiting import limiter
from app.modules.bot.services import tester_service
from app.modules.ops.repositories import ops_repo
from app.modules.pages.services import page_service
from app.modules.ops.routers.ops import OpsCaller, ops_reader
from app.modules.ops.services import test_lab, token_service, tester_budget

router = APIRouter(prefix="/api/ops/tester", tags=["ops:tester"])

TESTER_RATE_LIMIT = os.getenv("TESTER_RATE_LIMIT", "20/minute")
TESTER_DAILY_COST_USD = tester_budget.TESTER_DAILY_COST_USD
_MAX_MESSAGE_CHARS = 500
_spent_today = tester_budget.spent_today
_add_cost = tester_budget.add_cost


def tester_caller(caller: OpsCaller = Depends(ops_reader)) -> OpsCaller:
    """The admin, or an access token with scope "tester" or "qa"."""
    if caller.kind == "token" and caller.scope not in ("tester", "qa"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail=f"This access token has the '{caller.scope}' scope. Use a Tester or QA token.")
    return caller


def resolve_page(db: Session, caller: OpsCaller, page_id: uuid.UUID | None):
    """The Page this call is about. A token bound to a Page can only ever use that Page: naming another one
    is refused, naming none means the bound one. The admin login must name the Page."""
    bound = caller.page_id if caller.kind == "token" else None
    if bound is not None and page_id is not None and page_id != bound:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This token is bound to another Page.")
    wanted = page_id or bound
    if wanted is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="page_id is required.")
    page = page_service.get_page(db, wanted)
    if page is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found.")
    return page


def admin_only(caller: OpsCaller = Depends(ops_reader)) -> OpsCaller:
    if caller.kind != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin only.")
    return caller


class AskBody(BaseModel):
    page_id: uuid.UUID | None = None      # a bound token may omit it
    message: str = Field(min_length=1, max_length=_MAX_MESSAGE_CHARS)
    conversation_id: str | None = Field(default=None, max_length=40)
    reset: bool = False

    @field_validator("message")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("message must not be empty")
        return v


@router.get("/pages")
def find_pages(q: str = Query("", max_length=100), limit: int = Query(10, ge=1, le=25),
               caller: OpsCaller = Depends(tester_caller), db: Session = Depends(get_db)):
    """Find a page by name to get its id. Returns only the id, the name and how
    many live products the bot can serve — no owner or customer details."""
    bound = caller.page_id if caller.kind == "token" else None
    rows = ops_repo.find_pages_with_live_counts(db, q, limit, page_id=bound)
    items = [{"id": str(p.id), "name": p.page_name or p.page_username, "username": p.page_username,
              "live_products": n, "orders_allowed": bool(p.tester_orders_allowed)} for p, n in rows]
    return ok({"items": items, "count": len(items)}, "Pages found.")


class OrdersSwitch(BaseModel):
    allowed: bool


@router.put("/pages/{page_id}/orders")
def switch_test_orders(page_id: uuid.UUID, body: OrdersSwitch, caller: OpsCaller = Depends(tester_caller),
                       db: Session = Depends(get_db)):
    """Allow or forbid test customers to create orders on this Page. The admin may do it for any Page;
    a QA token only for the Page it is bound to. Keep it off for every real Page."""
    if caller.kind == "token" and (caller.scope != "qa" or caller.page_id != page_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only a QA token for this Page, or the admin.")
    page = page_service.set_tester_orders_allowed(db, page_id, body.allowed)
    if page is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found.")
    return ok({"id": str(page.id), "orders_allowed": bool(page.tester_orders_allowed)},
              "Test orders are now ON for this page." if body.allowed else "Test orders are now OFF for this page.")


@router.get("/products")
def tester_products(page_id: uuid.UUID | None = None, limit: int = Query(200, ge=1, le=500),
                    caller: OpsCaller = Depends(tester_caller), db: Session = Depends(get_db)):
    """Read-only list of what the bot can sell on this Page, to build realistic test messages:
    name, category, prices and availability (in stock / pre-order / out of stock). Never a stock count."""
    page = resolve_page(db, caller, page_id)
    items = ops_repo.list_sellable_products_for_tester(db, page.id, limit)
    return ok({"items": items, "count": len(items)}, "Products listed.")


class ApproveBody(BaseModel):
    page_id: uuid.UUID | None = None
    order_code: str = Field(min_length=6, max_length=20)


@router.post("/approve")
@limiter.limit(TESTER_RATE_LIMIT)
def approve_test_order(request: Request, body: ApproveBody, caller: OpsCaller = Depends(tester_caller),
                       db: Session = Depends(get_db)):
    """Confirm a TEST customer's order as the Page owner would, and return the exact message the
    customer would receive. Only orders of test customers can be approved; nothing goes to Meta."""
    page = resolve_page(db, caller, body.page_id)
    if caller.kind == "token" and caller.token_id is not None:
        if not token_service.use_call(db, caller.token_id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail="This token has used all of its calls. Create a new one.")
    result = tester_service.approve_test_order(db, page, body.order_code)
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No test order with that code on this page.")
    return ok(result, "Test order confirmed.")


class ScenarioBody(BaseModel):
    page_id: uuid.UUID | None = None
    messages: list[str] = Field(min_length=1, max_length=20)
    conversation_id: str | None = Field(default=None, max_length=40)
    reset: bool = True
    background: bool = False        # True: return the run at once, read the transcript from GET /runs/{id}

    @field_validator("messages")
    @classmethod
    def _clean(cls, v: list[str]) -> list[str]:
        out = [m.strip() for m in v]
        if any(not m or len(m) > _MAX_MESSAGE_CHARS for m in out):
            raise ValueError(f"every message must be 1-{_MAX_MESSAGE_CHARS} characters")
        return out


@router.post("/scenario")
@limiter.limit("6/minute")
async def run_scenario(request: Request, body: ScenarioBody, caller: OpsCaller = Depends(tester_caller),
                       db: Session = Depends(get_db)):
    """Run several customer messages in one conversation, in order, and return the whole transcript
    (reply, steps and cost per message). Each message uses one call of the token and counts against the
    daily AI budget; the run stops cleanly when either runs out."""
    page = resolve_page(db, caller, body.page_id)
    conversation = body.conversation_id or f"scn{uuid.uuid4().hex[:8]}"
    if body.background:
        run = test_lab.start_scenario(db, page, caller.token_id if caller.kind == "token" else None,
                                      messages=body.messages, conversation_id=conversation, reset=body.reset,
                                      spent_fn=_spent_today, add_fn=_add_cost)
        return ok({"run_id": str(run.id), "status": "running", "requested": len(body.messages)},
                  "Scenario started. Read the transcript from GET /api/ops/tester/runs/{run_id}.")
    turns, stopped, total = [], None, 0.0
    started = time.perf_counter()
    for i, text in enumerate(body.messages):
        if _spent_today() >= TESTER_DAILY_COST_USD:
            stopped = "The Bot Tester's daily AI budget is used up."
            break
        if caller.kind == "token" and caller.token_id is not None and not token_service.use_call(db, caller.token_id):
            stopped = "This token has used all of its calls."
            break
        result = await tester_service.run_message(page.id, text, conversation, body.reset and i == 0)
        cost = float(result.get("cost_usd") or 0.0)
        _add_cost(cost); total += cost
        turns.append({"message": text, "reply": result.get("reply"), "replies": result.get("replies"),
                      "trace": result.get("trace"), "cost_usd": cost, "error": result.get("error"),
                      "latency_ms": result.get("latency_ms"), "llm_calls": result.get("llm_calls")})
    run = test_lab.record_scenario(db, page, caller.token_id if caller.kind == "token" else None, conversation,
                                   turns, len(body.messages), stopped, time.perf_counter() - started)
    return ok({"run_id": str(run.id), "report": run.summary, "page": {"id": str(page.id), "name": page.page_name or page.page_username},
               "conversation_id": conversation, "turns": turns, "sent": len(turns),
               "requested": len(body.messages), "stopped": stopped, "cost_usd": round(total, 6)},
              "Scenario complete." if stopped is None else f"Scenario stopped early: {stopped}")


@router.post("/ask")
@limiter.limit(TESTER_RATE_LIMIT)
async def ask(request: Request, body: AskBody, caller: OpsCaller = Depends(tester_caller),
              db: Session = Depends(get_db)):
    page = resolve_page(db, caller, body.page_id)
    if _spent_today() >= TESTER_DAILY_COST_USD:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                            detail="The Bot Tester's daily AI budget is used up. Try again tomorrow.")
    if caller.kind == "token" and caller.token_id is not None:
        if not token_service.use_call(db, caller.token_id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail="This token has used all of its calls. Create a new one.")

    result = await tester_service.run_message(page.id, body.message, body.conversation_id, body.reset)
    _add_cost(float(result.get("cost_usd") or 0.0))
    result["page"] = {"id": str(page.id), "name": page.page_name or page.page_username}
    result["message"] = body.message
    return ok(result, "Dry run complete. Nothing was sent to Meta.")


@router.delete("/data")
def delete_test_data(caller: OpsCaller = Depends(admin_only), db: Session = Depends(get_db)):
    """Manual delete: remove every test customer's data now (admin only)."""
    summary = tester_service.purge(db, older_than=None)
    return ok(summary, "All Bot Tester data deleted.")
