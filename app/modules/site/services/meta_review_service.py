"""The demo sign-ins shown on the /meta-review guide, handed out only to someone who knows the guide password."""
import hmac

from fastapi import HTTPException, status

from app.core.settings import settings

# Throwaway accounts made for Meta's reviewers; the super admin creates them (see the guide's setup notes).
REVIEW_LOGINS = {
    "manager": {"email": "reviewer@nuronixis.com", "password": "Nx-Review-2026!"},
    "page": {"username": "metareview_shop", "password": "Nx-Shop-2026!"},
}


def unlock(password: str) -> dict:
    expected = settings.META_REVIEW_PASSWORD
    if not expected:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")
    if not hmac.compare_digest((password or "").encode(), expected.encode()):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Wrong password.")
    return REVIEW_LOGINS
