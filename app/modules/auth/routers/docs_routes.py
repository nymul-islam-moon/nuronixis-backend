"""API docs behind the admin login (N47).

FastAPI's default /docs, /redoc and /openapi.json are disabled in app.main
and served here instead, protected by HTTP Basic auth: the browser shows its
own login prompt and the admin email + password are checked against the
database (same check as the admin panel login).

Only FAILED attempts count against the per-IP LOGIN_RATE_LIMIT, so reading
the docs never locks the admin out but password guessing is throttled like
the admin login endpoint.
"""
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from limits import parse
from slowapi.util import get_remote_address
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.rate_limiting import LOGIN_RATE_LIMIT, limiter
from app.modules.auth.services import auth_service

router = APIRouter(include_in_schema=False)

_basic = HTTPBasic(auto_error=False)
_failed_limit = parse(LOGIN_RATE_LIMIT)
_NAMESPACE = "docs-auth-failed"


def _challenge(detail: str = "Admin login required.") -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": 'Basic realm="Nuronixis API docs"'},
    )


def require_docs_admin(
    request: Request,
    credentials: HTTPBasicCredentials | None = Depends(_basic),
    db: Session = Depends(get_db),
) -> None:
    ip = get_remote_address(request)
    if not limiter.limiter.test(_failed_limit, _NAMESPACE, ip):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed attempts. Try again later.",
        )
    if credentials is None:
        raise _challenge()
    try:
        auth_service.admin_login(db, credentials.username, credentials.password)
    except HTTPException:
        limiter.limiter.hit(_failed_limit, _NAMESPACE, ip)
        from app.modules.security.services import security_service   # N68: counts toward the permanent block
        security_service.login_failed(db, request, "docs", credentials.username)
        raise _challenge("Invalid email or password.")


@router.get("/openapi.json", dependencies=[Depends(require_docs_admin)])
def openapi_schema(request: Request) -> JSONResponse:
    return JSONResponse(request.app.openapi())


@router.get("/docs", dependencies=[Depends(require_docs_admin)])
def swagger_ui():
    return get_swagger_ui_html(openapi_url="/openapi.json", title="Nuronixis API — Docs")


@router.get("/redoc", dependencies=[Depends(require_docs_admin)])
def redoc_ui():
    return get_redoc_html(openapi_url="/openapi.json", title="Nuronixis API — ReDoc")
