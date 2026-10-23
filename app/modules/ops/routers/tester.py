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
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models
from app.constants import ReviewStatus
from app.core.api_response import ok
from app.core.database import get_db
from app.core.rate_limiting import limiter
from app.core.settings import settings
from app.modules.bot.services import tester_service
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
    live = (db.query(models.Product.page_id, func.count(models.Product.id).label("n"))
            .filter(models.Product.review_status == ReviewStatus.LIVE)
            .group_by(models.Product.page_id).subquery())
    query = db.query(models.Page, func.coalesce(live.c.n, 0)).outerjoin(live, live.c.page_id == models.Page.id)
    term = q.strip()
    if term:
        like = f"%{term}%"
        query = query.filter(models.Page.page_name.ilike(like) | models.Page.page_username.ilike(like))
    rows = query.order_by(models.Page.page_name).limit(limit).all()
    items = [{"id": str(p.id), "name": p.page_name or p.page_username, "username": p.page_username,
              "live_products": int(n)} for p, n in rows]
    return ok({"items": items, "count": len(items)}, "Pages found.")


@router.post("/ask")
@limiter.limit(TESTER_RATE_LIMIT)
async def ask(request: Request, body: AskBody, caller: OpsCaller = Depends(tester_caller),
              db: Session = Depends(get_db)):
    page = db.query(models.Page).filter(models.Page.id == body.page_id).first()
    if page is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found.")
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
