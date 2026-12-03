"""The bot off-list: admin, manager and page owner each turn the bot off with their own entry; the lowest level
is shown; the bot is silent while the list is not empty. Needs the local test database."""
import asyncio
import uuid

import pytest

try:
    from fastapi.testclient import TestClient
    import app.main as main
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    from app.modules.pages.services import bot_switch_service as svc
    with SessionLocal() as _db:
        _db.execute(models.Page.__table__.select().limit(1))
    OK = True
except Exception:  # noqa: BLE001
    OK = False

pytestmark = pytest.mark.skipif(not OK, reason="needs the local test database")


@pytest.fixture()
def world():
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    sa = models.Admin(email=f"bo-{tag}@t.local", password=auth.hash_password("pw12345678"), full_name="sa",
                      role="super_admin", is_active=True)
    mgr = models.Admin(email=f"bm-{tag}@t.local", password=auth.hash_password("pw12345678"), full_name="mgr",
                       role="manager", is_active=True)
    other = models.Admin(email=f"bx-{tag}@t.local", password=auth.hash_password("pw12345678"), full_name="other",
                         role="manager", is_active=True)
    db.add_all([sa, mgr, other])
    db.commit()
    page = models.Page(page_username=f"bo{tag}", page_password_hash=auth.hash_password("pw12345678"),
                       llm_enabled=True, manager_id=mgr.id)
    db.add(page)
    db.commit()
    tok = lambda email: {"Authorization": "Bearer " + auth.create_access_token({"email": email, "type": "admin"})}
    ctx = dict(db=db, page=page, c=TestClient(main.app), adm=tok(sa.email), mgr=tok(mgr.email), other=tok(other.email),
               own={"Authorization": "Bearer " + auth.create_access_token(
                   {"page_id": str(page.id), "type": "page", "session_epoch": page.session_epoch or 0})})
    yield ctx
    db.rollback()
    db.query(models.Page).filter_by(id=page.id).delete()
    db.query(models.Admin).filter(models.Admin.id.in_([sa.id, mgr.id, other.id])).delete(synchronize_session=False)
    db.commit()
    db.close()


def test_each_role_has_its_own_entry_and_the_lowest_level_is_shown(world):
    c, page, db = world["c"], world["page"], world["db"]
    pid = page.id
    assert c.get("/api/page/bot", headers=world["own"]).json()["data"] == {
        "active": True, "off_by": [], "shown_reason": None, "message": None}
    # admin off, then manager off: the manager is shown; the admin turning on removes only the admin's entry
    assert c.put(f"/api/admin/pages/{pid}/bot", json={"off": True}, headers=world["adm"]).status_code == 200
    r = c.get("/api/page/bot", headers=world["own"]).json()["data"]
    assert r["active"] is False and r["shown_reason"] == "admin" and r["message"] == "The bot was turned off by the admin."
    assert c.put(f"/api/manager/pages/{pid}/bot", json={"off": True}, headers=world["mgr"]).status_code == 200
    r = c.get("/api/page/bot", headers=world["own"]).json()["data"]
    assert r["off_by"] == ["admin", "manager"] and r["shown_reason"] == "manager" and "your manager" in r["message"]
    # the page owner turns it off too: "you" is shown, then only the owner's own entry goes when turning on
    r = c.put("/api/page/bot", json={"off": True}, headers=world["own"]).json()["data"]
    assert r["shown_reason"] == "page" and r["message"] == "The bot was turned off by you."
    r = c.put("/api/page/bot", json={"off": False}, headers=world["own"]).json()["data"]
    assert r["off_by"] == ["admin", "manager"] and r["active"] is False and r["shown_reason"] == "manager"
    assert c.put(f"/api/admin/pages/{pid}/bot", json={"off": False}, headers=world["adm"]).json()["data"]["off_by"] == ["manager"]
    assert c.put(f"/api/manager/pages/{pid}/bot", json={"off": False}, headers=world["mgr"]).json()["data"]["active"] is True


def test_the_subscription_side_still_counts_and_a_manager_only_reaches_own_pages(world):
    c, page, db = world["c"], world["page"], world["db"]
    page.llm_enabled = False                       # no active subscription: off even with an empty list
    db.commit()
    assert svc.is_active(page) is False and c.get("/api/page/bot", headers=world["own"]).json()["data"]["active"] is False
    r = c.put(f"/api/manager/pages/{page.id}/bot", json={"off": True}, headers=world["other"])
    assert r.status_code in (403, 404)             # another manager's page
    db.refresh(page)
    assert page.bot_off_by == []


def test_admin_and_manager_pages_carry_the_state(world):
    c, page = world["c"], world["page"]
    c.put(f"/api/admin/pages/{page.id}/bot", json={"off": True}, headers=world["adm"])
    detail = next(p for p in c.get(f"/api/admin/pages?limit=100&q={page.page_username}", headers=world["adm"]).json()["data"]["items"]
                  if p["id"] == str(page.id))
    assert detail["bot_active"] is False and detail["bot_shown_reason"] == "admin"
    mine = next(p for p in c.get("/api/manager/pages", headers=world["mgr"]).json()["data"]["items"]
                if p["id"] == str(page.id))
    assert mine["bot"]["active"] is False and mine["bot"]["shown_reason"] == "admin"
