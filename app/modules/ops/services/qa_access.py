"""What a QA access token (scope "qa") may do on the admin and page panel API.

The token is bound to one Page and lives a few hours. Through the normal panel
dependencies (core.auth) it acts as the admin and as its own Page's owner, but:

- it may READ (GET) almost everything; the token list itself is off limits;
- it may WRITE only the four routes in _TEST_WRITES, and the route then checks
  (guard_test_target) that the target is a Bot Tester customer (psid `test-…`);
- every other write is refused, so it can never touch real customers' orders or
  flags, passwords, billing, Meta credentials or other tokens.
"""
from __future__ import annotations

import re
import uuid

from fastapi import HTTPException, Request, status
from sqlalchemy.orm import Session

from app import models
from app.modules.bot.services import tester_context
from app.modules.customers.services import flag_service, order_review
from app.modules.ops.repositories import ops_repo
from app.modules.ops.services import token_service

_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_READ_DENIED = ("/api/admin/ops/tokens",)
_UUID = r"[0-9a-fA-F-]{36}"
_TEST_WRITES = (
    ("POST", re.compile(rf"^/api/page/orders/{_UUID}/(approve|cancel|mark-payment-correction)$")),
    ("POST", re.compile(r"^/api/page/flags$")),
    ("DELETE", re.compile(rf"^/api/page/flags/{_UUID}$")),
)


def is_qa_credential(raw: str | None) -> bool:
    return token_service.looks_like_token(raw)


def _forbidden(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def authenticate(db: Session, request: Request, raw: str) -> models.OpsToken:
    """The QA token for this request, or an HTTP error. Records the call in the token's access log."""
    ip = request.client.host if request.client else None
    token = token_service.authenticate(db, raw, ip)
    if token is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Invalid, expired or revoked access token.")
    if token.scope != "qa":
        raise _forbidden("This access token has the 'tester' scope. Use a QA token for the panels.")
    method, path = request.method.upper(), request.url.path
    if method in _READ_METHODS:
        if path.startswith(_READ_DENIED):
            raise _forbidden("A QA token cannot read the token list.")
    elif not any(m == method and rx.match(path) for m, rx in _TEST_WRITES):
        raise _forbidden("A QA token can only read, or change test data (test customers' orders and flags).")
    token_service.log_access(db, token.id, path, ip)
    request.state.qa_token_id = token.id
    return token


def first_admin(db: Session) -> models.Admin:
    admin = ops_repo.first_admin(db)
    if admin is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Admin not found")
    return admin


def bound_page(db: Session, token: models.OpsToken) -> models.Page:
    if token.page is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="The token's page no longer exists.")
    return token.page


def guard_test_target(request: Request, db: Session, *, page_id: uuid.UUID,
                      psid: str | None = None, order_id: uuid.UUID | None = None,
                      flag_id: uuid.UUID | None = None) -> None:
    """Called by the four writable routes. No-op for the normal logins; for a QA token the target must be
    a Bot Tester customer's order / flag."""
    if getattr(request.state, "qa_token_id", None) is None:
        return
    if order_id is not None:
        psid = order_review.psid_of_order(db, order_id)
    elif flag_id is not None:
        psid = flag_service.psid_of_flag(db, flag_id, page_id)
    if not tester_context.is_test_psid(psid):
        raise _forbidden("A QA token can only change test customers' data (Messenger id starting with 'test-').")
