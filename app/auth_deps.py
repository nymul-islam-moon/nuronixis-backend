"""Role-based dependency factories for admin routes.

Layered on top of `auth.get_current_admin` — that dep authenticates the JWT
and loads the Admin row; `require_role(...)` further checks `admin.role`.
"""
from fastapi import Depends, HTTPException, status
from app import auth, models


def require_role(*allowed_roles: str):
    """Return a FastAPI dependency that ensures the current admin's role is in
    `allowed_roles`. Roles: super_admin, moderator, support."""
    allowed = set(allowed_roles)

    def _dep(admin: models.Admin = Depends(auth.get_current_admin)) -> models.Admin:
        if admin.role not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Requires role in {sorted(allowed)}; you are '{admin.role}'.",
            )
        return admin

    return _dep
