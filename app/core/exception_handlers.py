"""Global FastAPI exception handlers.

Extracted from main.py so main.py contains only app wiring. Register with
`register(app)` from main.py.
"""
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.api_response import ApiErrorResponse, ErrorDetail


async def _http_exception_handler(request: Request, exc: StarletteHTTPException):
    detail = exc.detail
    if isinstance(detail, dict):
        message = detail.get("message", str(detail))
        errors = [
            ErrorDetail(field=k, message=str(v))
            for k, v in detail.items()
            if k != "message"
        ]
    else:
        message = str(detail)
        errors = []
    return JSONResponse(
        status_code=exc.status_code,
        content=ApiErrorResponse(success=False, message=message, errors=errors).model_dump(),
        # Keep headers the exception carries (WWW-Authenticate for the
        # docs' Basic-auth prompt, Retry-After, ...).
        headers=getattr(exc, "headers", None),
    )


async def _validation_exception_handler(request: Request, exc: RequestValidationError):
    errors = []
    for err in exc.errors():
        loc = [str(x) for x in err.get("loc", []) if x != "body"]
        field = ".".join(loc) if loc else "request"
        msg = err.get("msg", "")
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, "):]
        errors.append(ErrorDetail(field=field, message=msg))
    return JSONResponse(
        status_code=422,
        content=ApiErrorResponse(
            success=False,
            message="Validation failed.",
            errors=errors,
        ).model_dump(),
    )


async def _unhandled_exception_handler(request: Request, exc: Exception):
    return JSONResponse(
        status_code=500,
        content=ApiErrorResponse(
            success=False,
            message="An unexpected error occurred.",
            errors=[],
        ).model_dump(),
    )


def register(app: FastAPI) -> None:
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)
    app.add_exception_handler(RequestValidationError, _validation_exception_handler)
    app.add_exception_handler(Exception, _unhandled_exception_handler)
