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
        "type": "PAGE", "is_valid": True, "is_permanent": True, "expires_at": 0, "app_id": "555", "application": "Nuronixis",
        "scopes": ["pages_show_list", "pages_messaging", "pages_manage_metadata"]})
    monkeypatch.setattr(meta_graph, "get_subscribed_apps", lambda pid, tok: {
        "subscribed": True, "subscribed_fields": ["messages", "message_echoes"], "apps": [{"id": "555", "name": "Nuronixis"}]})
    monkeypatch.setattr(meta_graph, "get_messenger_profile", lambda pid, tok: {"greeting": [{"locale": "default", "text": "Hi!"}]})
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
    assert rows["messenger_greeting"]["value"] == ["Hi!"]
    assert all(row["ok"] for row in rows.values())
    assert r.json()["data"]["dashboard_url"] == "https://developers.facebook.com/apps/555/webhooks/"


def test_a_row_meta_refuses_shows_metas_error_and_the_others_still_load(world, monkeypatch):
    _db, page, _l, adm, c, _calls = world
    monkeypatch.setattr(meta_graph, "get_subscribed_apps", lambda pid, tok: {
        "subscribed": False, "subscribed_fields": [], "apps": [], "error": "(#200) Requires pages_manage_metadata permission"})
    rows = _rows(c.get(f"/api/admin/pages/{page.id}/meta-data", headers=adm))
    assert rows["webhook"]["ok"] is False and "pages_manage_metadata" in rows["webhook"]["error"]
    assert rows["page_name"]["ok"] and rows["token_valid"]["ok"]


def test_a_failed_page_call_marks_its_rows_not_ok(world, monkeypatch):
    _db, page, _l, adm, c, _calls = world

    def boom(pid, tok):
        raise meta_graph.MetaGraphError("(#100) nope")
    monkeypatch.setattr(meta_graph, "get_page_basic", boom)
    rows = _rows(c.get(f"/api/admin/pages/{page.id}/meta-data", headers=adm))
    assert not rows["page_id"]["ok"] and rows["page_id"]["error"] == "(#100) nope" and rows["token_valid"]["ok"]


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
    assert c.post(f"/api/admin/pages/{loose.id}/meta-data/refresh-subscription", headers=adm).status_code == 409
    assert calls == []


def test_only_an_admin_can_read_it(world):
    _db, page, _l, _adm, c, _calls = world
    assert c.get(f"/api/admin/pages/{page.id}/meta-data").status_code in (401, 403)
    assert c.post(f"/api/admin/pages/{page.id}/meta-data/refresh-subscription").status_code in (401, 403)
