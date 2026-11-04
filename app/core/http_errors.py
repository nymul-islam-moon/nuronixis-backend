"""One place for the small HTTP error helpers services raise."""
from fastapi import HTTPException, status


def bad_request(detail: str, code: int = status.HTTP_400_BAD_REQUEST) -> HTTPException:
    """An HTTPException to raise: 400 by default, or another code (404, 409, ...)."""
    return HTTPException(status_code=code, detail=detail)
