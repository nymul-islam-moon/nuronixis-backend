"""The demo sign-ins shown on the /meta-review guide.

The guide has no password: the reviewer opens it from the link in the review video, and nothing on the site links to
it. The sign-ins still come from the server (not the frontend bundle).
"""
# Throwaway accounts made for Meta's reviewers; the super admin creates them (see the guide's setup notes).
REVIEW_LOGINS = {
    "manager": {"email": "reviewer@nuronixis.com", "password": "Nx-Review-2026!"},
    "page": {"username": "metareview_shop", "password": "Nx-Shop-2026!"},
}


def logins() -> dict:
    return REVIEW_LOGINS
