"""The admin's live Meta data list: every row comes from a Meta call, a refused row shows Meta's own error,
the Page token never appears, and Refresh runs the real subscribe call before reading back. Meta is mocked.
Needs the local test database."""
import json
import uuid

import pytest

try:
    from fastapi.testclient import TestClient
    import app.main as main
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    from app.core.settings import settings
    from app.integrations import meta_graph
    with SessionLocal() as _db:
        _db.execute(models.Page.__table__.select().limit(1))
    OK = True
except Exception:  # noqa: BLE001
    OK = False

pytestmark = pytest.mark.skipif(not OK, reason="needs the local test database")

TOKEN = "EAAB-secret-page-token-123"


@pytest.fixture()
def world(monkeypatch):
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    page = models.Page(page_username=f"md{tag}", page_password_hash=auth.hash_password("pw12345678"),
                       meta_page_id=f"mp{tag}", is_meta_connected=True, meta_page_access_token=TOKEN)
    loose = models.Page(page_username=f"mx{tag}", page_password_hash=auth.hash_password("pw12345678"))
    sa = models.Admin(email=f"md-{tag}@t.local", password=auth.hash_password("pw12345678"), full_name="sa",
                      role="super_admin", is_active=True)
    db.add_all([page, loose, sa])
    db.commit()
    adm = {"Authorization": "Bearer " + auth.create_access_token({"email": sa.email, "type": "admin"})}
    calls = []
    monkeypatch.setattr(settings, "META_APP_ID", "555")
    monkeypatch.setattr(meta_graph, "get_page_basic", lambda pid, tok: {"id": pid, "name": "Nuronixis", "link": "https://fb.com/n"})
    monkeypatch.setattr(meta_graph, "get_page_picture", lambda pid: {"url": "https://scontent.example/n.jpg", "is_silhouette": False})
    monkeypatch.setattr(meta_graph, "debug_token", lambda tok, a, s: {
        "type": "PAGE", "is_valid": True, "is_permanent": True, "expires_at": 0, "app_id": "555", "application": "Nuronixis", "profile_id": "mp-from-token",
        "scopes": ["pages_show_list", "pages_messaging", "pages_manage_metadata"]})
    monkeypatch.setattr(meta_graph, "get_subscribed_apps", lambda pid, tok: {
        "subscribed": True, "subscribed_fields": ["messages", "message_echoes"], "apps": [{"id": "555", "name": "Nuronixis"}]})
    monkeypatch.setattr(meta_graph, "subscribe_page_to_webhook", lambda pid, tok: (calls.append(("subscribe", pid)) or (True, "subscribed")))
    yield db, page, loose, adm, TestClient(main.app), calls
    db.rollback()
    for p in (page, loose):
        db.query(models.Page).filter_by(id=p.id).delete()
    db.query(models.Admin).filter_by(id=sa.id).delete()
    db.commit()
    db.close()


def _rows(resp):
    return {r["key"]: r for r in resp.json()["data"]["rows"]}


def test_every_row_is_read_from_meta_and_says_where_from(world):
    _db, page, _l, adm, c, _calls = world
    r = c.get(f"/api/admin/pages/{page.id}/meta-data", headers=adm)
    assert r.status_code == 200
    rows = _rows(r)
    assert rows["page_name"]["value"] == "Nuronixis" and rows["page_name"]["source"].startswith("GET /{page-id}")
    assert rows["page_photo"]["kind"] == "image" and rows["page_photo"]["value"].startswith("https://")
    assert rows["token_expiry"]["value"] == "Never expires"
    assert "pages_manage_metadata" in rows["token_permissions"]["value"]
    assert rows["webhook_events"]["value"] == ["messages", "message_echoes"]
    assert "messenger_greeting" not in rows and "messenger_get_started" not in rows
    assert all(row["ok"] for row in rows.values())
    assert r.json()["data"]["dashboard_url"] == "https://developers.facebook.com/apps/555/webhooks/"
    assert r.json()["data"]["page_url"].startswith("https://www.facebook.com/")


def test_a_row_meta_refuses_shows_metas_error_and_the_others_still_load(world, monkeypatch):
    _db, page, _l, adm, c, _calls = world
    monkeypatch.setattr(meta_graph, "get_subscribed_apps", lambda pid, tok: {
        "subscribed": False, "subscribed_fields": [], "apps": [], "error": "(#200) Requires pages_manage_metadata permission"})
    rows = _rows(c.get(f"/api/admin/pages/{page.id}/meta-data", headers=adm))
    assert rows["webhook"]["ok"] is False and "pages_manage_metadata" in rows["webhook"]["error"]
    assert rows["page_name"]["ok"] and rows["token_valid"]["ok"]


def _refuse_page(monkeypatch):
    def boom(pid, tok):
        raise meta_graph.MetaGraphError("(#100) Object does not exist, cannot be loaded due to missing permission")
    monkeypatch.setattr(meta_graph, "get_page_basic", boom)


def test_when_meta_refuses_the_page_node_the_id_comes_from_the_token_and_the_saved_name_is_labelled(world, monkeypatch):
    _db, page, _l, adm, c, _calls = world
    page.page_name = "Nuronixis Saved"
    _db.commit()
    _refuse_page(monkeypatch)
    rows = _rows(c.get(f"/api/admin/pages/{page.id}/meta-data", headers=adm))
    assert rows["page_id"]["value"] == "mp-from-token" and rows["page_id"]["source"].startswith("GET /debug_token")
    assert rows["page_name"]["value"] == "Nuronixis Saved" and rows["page_name"]["source"].startswith("Saved when the Page was connected")
    assert "page_link" not in rows and all(r["ok"] for r in rows.values())


def test_with_no_saved_name_there_is_no_name_row_and_no_made_up_one(world, monkeypatch):
    _db, page, _l, adm, c, _calls = world
    page.page_name = None
    _db.commit()
    _refuse_page(monkeypatch)
    rows = _rows(c.get(f"/api/admin/pages/{page.id}/meta-data", headers=adm))
    assert "page_name" not in rows and rows["page_id"]["ok"]


def test_the_page_basic_read_falls_back_to_me(monkeypatch):
    seen = []

    def fake(path, params):
        seen.append(path)
        if path == "mp1":
            raise meta_graph.MetaGraphError("(#100) first refusal")
        return {"id": "mp1", "name": "Nuronixis"}
    monkeypatch.setattr(meta_graph, "_oauth_get", fake)
    assert meta_graph.get_page_basic("mp1", "tok") == {"id": "mp1", "name": "Nuronixis"} and seen == ["mp1", "me"]

    def both(path, params):
        raise meta_graph.MetaGraphError(f"refused {path}")
    monkeypatch.setattr(meta_graph, "_oauth_get", both)
    with pytest.raises(meta_graph.MetaGraphError, match="refused mp1"):
        meta_graph.get_page_basic("mp1", "tok")


def test_the_page_token_never_appears_even_if_an_error_quotes_it(world, monkeypatch):
    _db, page, _l, adm, c, _calls = world
    monkeypatch.setattr(meta_graph, "get_subscribed_apps", lambda pid, tok: {
        "subscribed": False, "subscribed_fields": [], "apps": [], "error": f"network error url=...access_token={TOKEN}"})
    r = c.get(f"/api/admin/pages/{page.id}/meta-data", headers=adm)
    assert TOKEN not in json.dumps(r.json())
    assert TOKEN not in json.dumps(c.post(f"/api/admin/pages/{page.id}/meta-data/refresh-subscription", headers=adm).json())


def test_refresh_subscribes_first_then_reads_back(world):
    _db, page, _l, adm, c, calls = world
    r = c.post(f"/api/admin/pages/{page.id}/meta-data/refresh-subscription", headers=adm)
    assert r.status_code == 200 and calls == [("subscribe", page.meta_page_id)]
    data = r.json()["data"]
    assert data["refresh"] == {"ok": True, "message": "subscribed"} and data["rows"]


def test_a_failed_subscribe_is_reported_not_hidden(world, monkeypatch):
    _db, page, _l, adm, c, _calls = world
    monkeypatch.setattr(meta_graph, "subscribe_page_to_webhook", lambda pid, tok: (False, "(#200) permission denied"))
    data = c.post(f"/api/admin/pages/{page.id}/meta-data/refresh-subscription", headers=adm).json()["data"]
    assert data["refresh"] == {"ok": False, "message": "(#200) permission denied"}


def test_a_page_without_meta_has_no_rows_and_cannot_refresh(world):
    _db, _p, loose, adm, c, calls = world
    data = c.get(f"/api/admin/pages/{loose.id}/meta-data", headers=adm).json()["data"]
    assert data["status"] == "not_connected" and data["rows"] == []
    assert data["dashboard_url"] is None and data["page_url"] is None       # no link to anyone's Meta dashboard
    assert c.post(f"/api/admin/pages/{loose.id}/meta-data/refresh-subscription", headers=adm).status_code == 409
    assert calls == []


def test_only_an_admin_can_read_it(world):
    _db, page, _l, _adm, c, _calls = world
    assert c.get(f"/api/admin/pages/{page.id}/meta-data").status_code in (401, 403)
    assert c.post(f"/api/admin/pages/{page.id}/meta-data/refresh-subscription").status_code in (401, 403)


def test_a_manager_gets_the_same_check_for_their_own_page_only(world):
    db, page, loose, _adm, c, calls = world
    tag = uuid.uuid4().hex[:8]
    m1 = models.Admin(email=f"m1-{tag}@t.local", password=auth.hash_password("pw12345678"), full_name="M1", role="manager", is_active=True)
    m2 = models.Admin(email=f"m2-{tag}@t.local", password=auth.hash_password("pw12345678"), full_name="M2", role="manager", is_active=True)
    db.add_all([m1, m2])
    db.commit()
    page.manager_id = m1.id
    db.commit()
    h = lambda m: {"Authorization": "Bearer " + auth.create_access_token({"email": m.email, "type": "admin"})}
    try:
        r = c.get(f"/api/manager/pages/{page.id}/meta-data", headers=h(m1))
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["status"] == "connected" and _rows(r)["page_name"]["value"] == "Nuronixis"
        assert data["dashboard_url"] is None                                   # the developer dashboard is the app owner's
        assert TOKEN not in r.text
        r = c.post(f"/api/manager/pages/{page.id}/meta-data/refresh-subscription", headers=h(m1))
        assert r.status_code == 200 and ("subscribe", page.meta_page_id) in calls
        assert c.get(f"/api/manager/pages/{page.id}/meta-data", headers=h(m2)).status_code == 404        # not their Page
        assert c.post(f"/api/manager/pages/{page.id}/meta-data/refresh-subscription", headers=h(m2)).status_code == 404
        assert c.get(f"/api/manager/pages/{loose.id}/meta-data", headers=h(m1)).status_code == 404
    finally:
        page.manager_id = None
        db.commit()
        db.query(models.Admin).filter(models.Admin.id.in_([m1.id, m2.id])).delete(synchronize_session=False)
        db.commit()
