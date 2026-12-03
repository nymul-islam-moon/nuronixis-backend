import uuid
from typing import List, Optional
from sqlalchemy.orm import Session
from app import models
from app.core.list_query import ListParams, paginate, search, sorted_by


def get_by_id(db: Session, page_id: uuid.UUID) -> Optional[models.Page]:
    return db.query(models.Page).filter(models.Page.id == page_id).first()


def list_all(db: Session) -> List[models.Page]:
    return db.query(models.Page).order_by(models.Page.created_at.desc()).all()


PAGE_SORTS = {
    "created_at": models.Page.created_at,
    "page_name": models.Page.page_name,
    "page_username": models.Page.page_username,
    "is_meta_connected": models.Page.is_meta_connected,
}


def list_page(db: Session, params: ListParams, *, manager_id: Optional[uuid.UUID] = None,
              meta: Optional[bool] = None) -> tuple[List[models.Page], int]:
    """One page of Pages (newest first by default). Search matches name and username;
    `manager_id` limits to one manager's Pages; `meta` filters connected / pending."""
    q = db.query(models.Page)
    if manager_id is not None:
        q = q.filter(models.Page.manager_id == manager_id)
    if meta is not None:
        q = q.filter(models.Page.is_meta_connected.is_(meta))
    q = search(q, params.q, models.Page.page_name, models.Page.page_username)
    q = sorted_by(q, params, PAGE_SORTS, default="created_at", tiebreak=models.Page.id)
    return paginate(q, params)


def stats(db: Session) -> dict:
    """Page counts for the admin dashboard: all, and those under a live paying subscription."""
    from sqlalchemy import func  # noqa: PLC0415
    total = db.query(func.count(models.Page.id)).scalar() or 0
    active = (db.query(func.count(models.Page.id))
              .join(models.PageAccount, models.PageAccount.page_id == models.Page.id)
              .filter(models.PageAccount.subscription_state == "active").scalar()) or 0
    return {"total": int(total), "active": int(active), "inactive": int(total) - int(active)}


def options(db: Session, params: ListParams, *, manager_id: Optional[uuid.UUID] = None):
    """Id + name rows for a searchable picker, name order."""
    q = db.query(models.Page.id, models.Page.page_name, models.Page.page_username)
    if manager_id is not None:
        q = q.filter(models.Page.manager_id == manager_id)
    q = search(q, params.q, models.Page.page_name, models.Page.page_username)
    q = q.order_by(models.Page.page_name.asc().nulls_last(), models.Page.id)
    return paginate(q, params)


def create(db: Session, page: models.Page) -> models.Page:
    db.add(page)
    db.commit()
    db.refresh(page)
    return page


def get_by_username(db: Session, page_username: str) -> Optional[models.Page]:
    return db.query(models.Page).filter(models.Page.page_username == page_username).first()


def get_by_meta_page_id(db: Session, meta_page_id: str) -> Optional[models.Page]:
    return db.query(models.Page).filter(models.Page.meta_page_id == meta_page_id).first()


def get_other_by_meta_page_id(db: Session, meta_page_id: str, exclude_id: uuid.UUID) -> Optional[models.Page]:
    """Another `pages` row already holding this Facebook Page, if any."""
    return (
        db.query(models.Page)
        .filter(models.Page.meta_page_id == meta_page_id, models.Page.id != exclude_id)
        .first()
    )


def list_by_connected_fb_user(db: Session, fb_user_id: str) -> List[models.Page]:
    return db.query(models.Page).filter(models.Page.meta_connected_by_fb_user_id == fb_user_id).all()


def list_meta_connected(db: Session) -> List[models.Page]:
    return db.query(models.Page).filter(models.Page.is_meta_connected.is_(True)).all()


def names_by_id(db: Session) -> dict:
    """{page id: page name} for every page."""
    return {p.id: p.page_name for p in db.query(models.Page.id, models.Page.page_name).all()}


def set_bot_off_by(db: Session, page: models.Page, roles: list[str]) -> models.Page:
    page.bot_off_by = list(roles)
    db.commit()
    db.refresh(page)
    return page


def set_llm_enabled(db: Session, page: models.Page, enabled: bool) -> models.Page:
    page.llm_enabled = enabled
    db.commit()
    db.refresh(page)
    return page


def update_meta(db: Session, page: models.Page, changes: dict) -> models.Page:
    for k, v in changes.items():
        setattr(page, k, v)
    db.commit()
    db.refresh(page)
    return page


def profile_picture_in_use(db: Session, name: str) -> bool:
    """True while some page still points at this stored photo file (identical
    photos share one content-hash file)."""
    return db.query(models.Page.id).filter(models.Page.profile_picture == name).first() is not None


def get_llm_enabled(db: Session, page_id: uuid.UUID) -> bool:
    """Return True iff the page exists and has llm_enabled set."""
    page = db.query(models.Page).filter(models.Page.id == page_id).first()
    if not page:
        return False
    return bool(page.llm_enabled)


# ── Admin-triggered password reset (S2.M2 pivoted) ────────────────────────

def reset_password_and_bump_epoch(
    db: Session, page: models.Page, new_password_hash: str
) -> models.Page:
    """Set the new password hash AND increment session_epoch in one commit.
    Bumping the epoch invalidates every access/refresh token previously
    issued for this page (see core.auth.get_current_page)."""
    page.page_password_hash = new_password_hash
    page.session_epoch = (page.session_epoch or 0) + 1
    db.commit()
    db.refresh(page)
    return page


def list_for_manager(db: Session, manager_id: uuid.UUID) -> List[models.Page]:
    return (db.query(models.Page).filter(models.Page.manager_id == manager_id)
            .order_by(models.Page.created_at.desc()).all())


def get_for_manager(db: Session, page_id: uuid.UUID, manager_id: uuid.UUID) -> Optional[models.Page]:
    return (db.query(models.Page)
            .filter(models.Page.id == page_id, models.Page.manager_id == manager_id).first())


def count_by_manager(db: Session, manager_ids=None) -> dict:
    """{manager id: Pages} (only the given managers when `manager_ids` is set)."""
    from sqlalchemy import func
    q = (db.query(models.Page.manager_id, func.count(models.Page.id))
         .filter(models.Page.manager_id.isnot(None)))
    if manager_ids is not None:
        q = q.filter(models.Page.manager_id.in_(list(manager_ids)))
    rows = q.group_by(models.Page.manager_id).all()
    return {mid: n for mid, n in rows}
