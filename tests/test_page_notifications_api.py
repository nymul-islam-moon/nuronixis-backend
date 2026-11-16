"""Page owners get the same notifications API, scoped to their own Page."""
import uuid

import pytest

try:
    from fastapi.testclient import TestClient
    import app.main as main
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    from app.modules.admin.services import notification_service as ns
    with SessionLocal() as _db:
        _db.execute(models.AdminNotification.__table__.select().limit(1))
    DB_OK = True
except Exception:  # noqa: BLE001
    DB_OK = False

pytestmark = pytest.mark.skipif(not DB_OK, reason="needs the local test database")


@pytest.fixture()
def world():
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    p1 = models.Page(page_username=f"o1{tag}", page_password_hash="x", page_name="Owner One")
    p2 = models.Page(page_username=f"o2{tag}", page_password_hash="x", page_name="Owner Two")
    db.add_all([p1, p2])
    db.commit()
    tok = lambda p: {"Authorization": "Bearer " + auth.create_access_token(
        {"page_id": str(p.id), "type": "page", "session_epoch": p.session_epoch or 0})}
    yield dict(db=db, c=TestClient(main.app), p1=p1, p2=p2, h1=tok(p1), h2=tok(p2))
    db.rollback()
    for p in (p1, p2):
        db.delete(db.get(models.Page, p.id))
    db.commit()
    db.close()


def test_page_owner_sees_and_manages_only_their_own(world):
    db, c = world["db"], world["c"]
    for p in (world["p1"], world["p2"]):
        ns.raise_notice(db, ns.page_owner(p.id), kind="products_approved", category="products", severity="info",
                        label="Products approved", title=f"{p.page_name} · 2 products are live", link="/page/products")
    ns.raise_notice(db, ns.ADMIN, kind="x", category="system", severity="info", label="x", title="admin only", link="/")
    r = c.get("/api/page/notifications", headers=world["h1"])
    assert r.status_code == 200, r.text
    items = r.json()["data"]["items"]
    assert [i["title"] for i in items] == ["Owner One · 2 products are live"]
    s = c.get("/api/page/notifications/summary", headers=world["h1"]).json()["data"]
    assert s["unread"] == 1
    other = c.get("/api/page/notifications", headers=world["h2"]).json()["data"]["items"][0]["id"]
    assert c.delete(f"/api/page/notifications/{other}", headers=world["h1"]).status_code == 404
    assert c.post("/api/page/notifications/read", json={"all": True}, headers=world["h1"]).json()["data"]["updated"] == 1
    assert c.get("/api/page/notifications/summary", headers=world["h2"]).json()["data"]["unread"] == 1
    assert c.get("/api/page/notifications").status_code in (401, 403)
    db.query(models.AdminNotification).filter_by(title="admin only").delete()
    db.commit()


def test_page_owner_stream_ticket(world, monkeypatch):
    from app.integrations import stream_tickets
    issued = {}

    async def fake_issue(kind, subject, job_id):
        issued["k"] = (kind, subject)
        return "tk"
    monkeypatch.setattr(stream_tickets, "issue", fake_issue)
    r = world["c"].post("/api/page/notifications/stream-ticket", headers=world["h1"])
    assert r.status_code == 200 and issued["k"] == ("page-notifications", f"page:{world['p1'].id}")
