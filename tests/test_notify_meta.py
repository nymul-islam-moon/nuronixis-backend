"""Meta connection changes reach the super admin and the Page's manager."""
import uuid

import pytest

try:
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    from app.modules.pages.services import page_service
    with SessionLocal() as _db:
        _db.execute(models.AdminNotification.__table__.select().limit(1))
    DB_OK = True
except Exception:  # noqa: BLE001
    DB_OK = False

pytestmark = pytest.mark.skipif(not DB_OK, reason="needs the local test database")


@pytest.fixture()
def world(monkeypatch):
    monkeypatch.setattr(page_service, "subscribe_page_to_webhook", lambda *a, **k: (True, "ok"))
    monkeypatch.setattr(page_service, "unsubscribe_page_from_webhook", lambda *a, **k: (True, "ok"))
    monkeypatch.setattr(page_service.profile_picture_service, "store_for_page", lambda *a, **k: None)
    monkeypatch.setattr(page_service.profile_picture_service, "remove_for_page", lambda *a, **k: None)
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    mgr = models.Admin(email=f"mm-{tag}@t.local", password=auth.hash_password("pw12345678"), full_name="MM", role="manager", is_active=True)
    db.add(mgr)
    db.commit()
    page = models.Page(page_username=f"mt{tag}", page_password_hash="x", manager_id=mgr.id)
    db.add(page)
    db.commit()
    yield dict(db=db, page=page, mgr=mgr, tag=tag)
    db.rollback()
    db.query(models.AdminNotification).filter(models.AdminNotification.page_id == page.id).delete()
    p = db.get(models.Page, page.id)
    if p:
        db.delete(p)
    db.query(models.Admin).filter_by(id=mgr.id).delete()
    db.commit()
    db.close()


def _notices(db, page, recipient_id=None, kind=None):
    q = db.query(models.AdminNotification).filter(models.AdminNotification.page_id == page.id)
    q = q.filter(models.AdminNotification.recipient_id == recipient_id) if recipient_id else q.filter(models.AdminNotification.recipient_id.is_(None))
    if kind:
        q = q.filter(models.AdminNotification.kind == kind)
    return q.order_by(models.AdminNotification.created_at).all()


def test_connect_problem_and_reconnect(world):
    db, page, mgr = world["db"], world["page"], world["mgr"]
    meta_id = "9" + world["tag"].replace("a", "1").replace("b", "2").replace("c", "3").replace("d", "4").replace("e", "5").replace("f", "6")
    assert page_service.bind_meta_page_oauth(db, page, meta_id, "Tea House", None, "tok", "fb1")["status"] == "connected"
    for who in (None, mgr.id):
        conn = _notices(db, page, who, "meta_connected")
        assert len(conn) == 1 and conn[0].severity == "info" and conn[0].category == "meta"
    assert _notices(db, page, None, "meta_connected")[0].link == f"/console/pages/{page.id}"
    assert _notices(db, page, mgr.id, "meta_connected")[0].link == f"/console/pages/{page.id}"

    # Meta stops accepting the token
    assert page_service.mark_meta_disconnected(meta_id, "Error validating access token", db=db) == 1
    for who in (None, mgr.id):
        prob = [n for n in _notices(db, page, who) if n.dedupe_key == f"meta:{page.id}"]
        assert len(prob) == 1 and prob[0].severity == "critical" and prob[0].details["Reason"] == "Error validating access token"
        assert prob[0].resolved_at is None

    # the owner connects again: the problem is resolved for both
    page_service.bind_meta_page_oauth(db, page, meta_id, "Tea House", None, "tok2", "fb1")
    for who in (None, mgr.id):
        prob = [n for n in _notices(db, page, who) if n.dedupe_key == f"meta:{page.id}"][0]
        db.refresh(prob)
        assert prob.resolved_at is not None and prob.details["Outcome"] == "Reconnected"

    # an explicit disconnect is a warning, and it ends the "connected" line
    page_service.disconnect_meta_for_page(db, page)
    open_prob = [n for n in _notices(db, page) if n.dedupe_key == f"meta:{page.id}" and n.resolved_at is None]
    assert len(open_prob) == 1 and open_prob[0].kind == "meta_disconnected" and open_prob[0].severity == "warning"
    assert all(n.resolved_at is not None for n in _notices(db, page, None, "meta_connected"))


def test_deleting_a_page_does_not_announce_a_disconnect(world):
    db, page = world["db"], world["page"]
    page.is_meta_connected, page.meta_page_id, page.meta_page_access_token = True, "77" + world["tag"][:6], "tok"
    db.commit()
    page_service.disconnect_meta_for_page(db, page, notify=False)
    db.refresh(page)
    assert page.is_meta_connected is False
    assert _notices(db, page) == []
