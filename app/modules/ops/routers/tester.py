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
import uuid
from datetime import datetime

import redis
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.core.api_response import ok
from app.core.database import get_db
from app.core.rate_limiting import limiter
from app.core.settings import settings
from app.modules.bot.services import tester_service
from app.modules.ops.repositories import ops_repo
from app.modules.pages.services import page_service
from app.modules.ops.routers.ops import OpsCaller, ops_reader
from app.modules.ops.services import token_service

router = APIRouter(prefix="/api/ops/tester", tags=["ops:tester"])

TESTER_RATE_LIMIT = os.getenv("TESTER_RATE_LIMIT", "20/minute")
TESTER_DAILY_COST_USD = float(os.getenv("TESTER_DAILY_COST_USD", "2.0"))
_MAX_MESSAGE_CHARS = 500

_redis_client: redis.Redis | None = None


def _redis() -> redis.Redis:
    global _redis_client
    if _redis_client is None:
        _redis_client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True,
                                             socket_timeout=2, socket_connect_timeout=2)
    return _redis_client


def _cost_key() -> str:
    return f"nuronixis:tester:cost:{datetime.utcnow():%Y%m%d}"


def _spent_today() -> float:
    try:
        return float(_redis().get(_cost_key()) or 0.0)
    except Exception:  # noqa: BLE001 — Redis blip must not take the tester down
        return 0.0


def _add_cost(usd: float) -> None:
    if usd <= 0:
        return
    try:
        key = _cost_key()
        _redis().incrbyfloat(key, usd)
        _redis().expire(key, 2 * 24 * 3600)
    except Exception:  # noqa: BLE001
        pass


def tester_caller(caller: OpsCaller = Depends(ops_reader)) -> OpsCaller:
    """The admin, or an access token with scope "tester"."""
    if caller.kind == "token" and caller.scope != "tester":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail=f"This access token has the '{caller.scope}' scope. Use a Tester token.")
    return caller


def admin_only(caller: OpsCaller = Depends(ops_reader)) -> OpsCaller:
    if caller.kind != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin only.")
    return caller


class AskBody(BaseModel):
    page_id: uuid.UUID
    message: str = Field(min_length=1, max_length=_MAX_MESSAGE_CHARS)
    conversation_id: str | None = Field(default=None, max_length=40)
    reset: bool = False
    # Try the new AI engine ("ai") or the current one ("classic") for this message
    # only; empty = whatever the server is set to.
    engine: str | None = Field(None, pattern="^(ai|classic)$")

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
    rows = ops_repo.find_pages_with_live_counts(db, q, limit)
    items = [{"id": str(p.id), "name": p.page_name or p.page_username, "username": p.page_username,
              "live_products": n, "orders_allowed": bool(p.tester_orders_allowed)} for p, n in rows]
    return ok({"items": items, "count": len(items)}, "Pages found.")


class OrdersSwitch(BaseModel):
    allowed: bool


@router.put("/pages/{page_id}/orders")
def switch_test_orders(page_id: uuid.UUID, body: OrdersSwitch, caller: OpsCaller = Depends(admin_only),
                       db: Session = Depends(get_db)):
    """Admin only: allow or forbid test customers to create orders on this Page. Keep it off
    for every real Page; switch it on only for your own test Page."""
    page = page_service.set_tester_orders_allowed(db, page_id, body.allowed)
    if page is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found.")
    return ok({"id": str(page.id), "orders_allowed": bool(page.tester_orders_allowed)},
              "Test orders are now ON for this page." if body.allowed else "Test orders are now OFF for this page.")


@router.get("/products")
def tester_products(page_id: uuid.UUID, limit: int = Query(200, ge=1, le=500),
                    caller: OpsCaller = Depends(tester_caller), db: Session = Depends(get_db)):
    """Read-only list of what the bot can sell on this Page, to build realistic test messages:
    name, category, prices and availability (in stock / pre-order / out of stock). Never a stock count."""
    if page_service.get_page(db, page_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found.")
    items = ops_repo.list_sellable_products_for_tester(db, page_id, limit)
    return ok({"items": items, "count": len(items)}, "Products listed.")


class ApproveBody(BaseModel):
    page_id: uuid.UUID
    order_code: str = Field(min_length=6, max_length=20)


@router.post("/approve")
@limiter.limit(TESTER_RATE_LIMIT)
def approve_test_order(request: Request, body: ApproveBody, caller: OpsCaller = Depends(tester_caller),
                       db: Session = Depends(get_db)):
    """Confirm a TEST customer's order as the Page owner would, and return the exact message the
    customer would receive. Only orders of test customers can be approved; nothing goes to Meta."""
    page = page_service.get_page(db, body.page_id)
    if page is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found.")
    if caller.kind == "token" and caller.token_id is not None:
        if not token_service.use_call(db, caller.token_id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail="This token has used all of its calls. Create a new one.")
    result = tester_service.approve_test_order(db, page, body.order_code)
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No test order with that code on this page.")
    return ok(result, "Test order confirmed.")


class ScenarioBody(BaseModel):
    page_id: uuid.UUID
    messages: list[str] = Field(min_length=1, max_length=20)
    conversation_id: str | None = Field(default=None, max_length=40)
    reset: bool = True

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
    page = page_service.get_page(db, body.page_id)
    if page is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found.")
    conversation = body.conversation_id or f"scn{uuid.uuid4().hex[:8]}"
    turns, stopped, total = [], None, 0.0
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
                      "trace": result.get("trace"), "cost_usd": cost, "error": result.get("error")})
    return ok({"page": {"id": str(page.id), "name": page.page_name or page.page_username},
               "conversation_id": conversation, "turns": turns, "sent": len(turns),
               "requested": len(body.messages), "stopped": stopped, "cost_usd": round(total, 6)},
              "Scenario complete." if stopped is None else f"Scenario stopped early: {stopped}")


@router.post("/ask")
@limiter.limit(TESTER_RATE_LIMIT)
async def ask(request: Request, body: AskBody, caller: OpsCaller = Depends(tester_caller),
              db: Session = Depends(get_db)):
    page = page_service.get_page(db, body.page_id)
    if page is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found.")
    if _spent_today() >= TESTER_DAILY_COST_USD:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                            detail="The Bot Tester's daily AI budget is used up. Try again tomorrow.")
    if caller.kind == "token" and caller.token_id is not None:
        if not token_service.use_call(db, caller.token_id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail="This token has used all of its calls. Create a new one.")

    result = await tester_service.run_message(page.id, body.message, body.conversation_id, body.reset,
                                                  engine=body.engine)
    _add_cost(float(result.get("cost_usd") or 0.0))
    result["page"] = {"id": str(page.id), "name": page.page_name or page.page_username}
    result["message"] = body.message
    return ok(result, "Dry run complete. Nothing was sent to Meta.")


@router.delete("/data")
def delete_test_data(caller: OpsCaller = Depends(admin_only), db: Session = Depends(get_db)):
    """Manual delete: remove every test customer's data now (admin only)."""
    summary = tester_service.purge(db, older_than=None)
    return ok(summary, "All Bot Tester data deleted.")
