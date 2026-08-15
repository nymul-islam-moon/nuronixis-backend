"""Standard API response models and builder helpers.

Layer contract:
  - Success  → ok(data, message)            → ApiResponse
  - Paginated → paginated(items, ...)        → ApiResponse
  - Errors    → raised as HTTPException; handled globally in main.py

Every endpoint returns ok() or paginated(). Error shape is enforced
automatically by the exception handlers registered in main.py.
"""
from typing import Any, Generic, List, Optional, TypeVar

from pydantic import BaseModel

T = TypeVar("T")


class ErrorDetail(BaseModel):
    field: Optional[str] = None
    message: str


class Pagination(BaseModel):
    count: int
    offset: int
    limit: int
    has_next: bool


class PaginatedData(BaseModel, Generic[T]):
    items: List[T]
    pagination: Pagination


class ApiResponse(BaseModel, Generic[T]):
    success: bool = True
    message: str
    data: Optional[T] = None


class ApiErrorResponse(BaseModel):
    success: bool = False
    message: str
    errors: List[ErrorDetail] = []


# ---- builders ---------------------------------------------------------------

def ok(data: Any = None, message: str = "Success.") -> ApiResponse:
    return ApiResponse(success=True, message=message, data=data)


def paginated(
    items: list,
    count: int,
    offset: int,
    limit: int,
    message: str = "Data retrieved successfully.",
) -> ApiResponse:
    return ApiResponse(
        success=True,
        message=message,
        data={
            "items": items,
            "pagination": {
                "count": count,
                "offset": offset,
                "limit": limit,
                "has_next": (offset + limit) < count,
            },
        },
    )
