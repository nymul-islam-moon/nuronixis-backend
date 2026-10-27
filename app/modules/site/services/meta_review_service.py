"""The demo sign-ins shown on the /meta-review guide, handed out only to someone who knows the guide password."""
import hmac

from fastapi import HTTPException, status


# Password of the /meta-review guide; shown in the review video and in the reviewer instructions.
GUIDE_PASSWORD = "Nx-Meta-Review-2026"

# Throwaway accounts made for Meta's reviewers; the super admin creates them (see the guide's setup notes).
REVIEW_LOGINS = {
    "manager": {"email": "reviewer@nuronixis.com", "password": "Nx-Review-2026!"},
    "page": {"username": "metareview_shop", "password": "Nx-Shop-2026!"},
}


def unlock(password: str) -> dict:
    if not hmac.compare_digest((password or "").encode(), GUIDE_PASSWORD.encode()):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Wrong password.")
    return REVIEW_LOGINS
