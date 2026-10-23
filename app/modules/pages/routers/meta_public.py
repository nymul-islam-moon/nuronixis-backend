"""Public Meta endpoints (no JWT) — /api/meta/*

- GET  /api/meta/oauth/callback       Facebook Login for Business redirect target
- POST /api/meta/deauthorize          Meta: a user removed the Nuronixis app
- POST /api/meta/data-deletion        Meta: a user asked for their data to be deleted
- GET  /api/meta/data-deletion-status Status page lookup (nuronixis.com/data-deletion?code=)
"""
from fastapi import APIRouter, Depends, Form, HTTPException, Query, status
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.api_response import ok
from app.core.database import get_db
from app.core.settings import settings
from app.integrations.arq_queue import get_arq_pool
from app.modules.pages.services import meta_compliance_service, meta_oauth_service

router = APIRouter(prefix="/api/meta", tags=["meta"])


@router.get("/oauth/callback", include_in_schema=False)
def oauth_callback(code: str | None = Query(None), state: str | None = Query(None),
                   error: str | None = Query(None), db: Session = Depends(get_db)):
    """Always ends in a 302 back to the frontend; never carries tokens."""
    url = meta_oauth_service.handle_callback(db, code, state, error)
    return RedirectResponse(url, status_code=status.HTTP_302_FOUND)


def _parse(signed_request: str) -> dict:
    try:
        return meta_compliance_service.parse_signed_request(signed_request, settings.META_APP_SECRET)
    except meta_compliance_service.SignedRequestError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid signed_request.")


@router.post("/deauthorize")
def deauthorize(signed_request: str = Form(...), db: Session = Depends(get_db)):
    payload = _parse(signed_request)
    count = meta_compliance_service.handle_deauthorize(db, payload["user_id"])
    return ok({"disconnected_pages": count}, "Deauthorization processed.")


@router.post("/data-deletion")
async def data_deletion(signed_request: str = Form(...), db: Session = Depends(get_db)):
    payload = _parse(signed_request)
    req = meta_compliance_service.create_deletion_request(db, payload["user_id"])
    pool = await get_arq_pool()
    await pool.enqueue_job("meta_data_deletion_task", str(req.id))
    # Meta requires exactly {"url", "confirmation_code"} at the top level, so
    # this endpoint deliberately skips the ApiResponse wrapper.
    return JSONResponse({
        "url": f"{settings.FRONTEND_URL.rstrip('/')}/data-deletion?code={req.confirmation_code}",
        "confirmation_code": req.confirmation_code,
    })


@router.get("/data-deletion-status")
def data_deletion_status(code: str = Query(...), db: Session = Depends(get_db)):
    req = meta_compliance_service.get_deletion_status(db, code)
    if req is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown confirmation code.")
    return ok({"code": req.confirmation_code, "status": req.status}, "Deletion status retrieved.")
