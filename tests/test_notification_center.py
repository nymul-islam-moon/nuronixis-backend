"""Notification centre: one line per problem, resolve, read, filters, paging, bulk actions, 30-day history,
and every bell (super admin, manager, Page owner) kept apart."""
import uuid
from datetime import datetime, timedelta

import pytest

try:
    from fastapi.testclient import TestClient
    import app.main as main
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    from app.modules.admin.services import notification_service as ns
    from app.modules.admin.repositories.notification_repo import ADMIN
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
    sa = models.Admin(email=f"sa-{tag}@t.local", password=auth.hash_password("pw12345678"), full_name="SA", role="super_admin", is_active=True)
    m1 = models.Admin(email=f"m1-{tag}@t.local", password=auth.hash_password("pw12345678"), full_name="M1", role="manager", is_active=True)
    m2 = models.Admin(email=f"m2-{tag}@t.local", password=auth.hash_password("pw12345678"), full_name="M2", role="manager", is_active=True)
    page = models.Page(page_username=f"nc{tag}", page_password_hash="x", page_name=f"Shop {tag}")
    db.add_all([sa, m1, m2, page])
    db.commit()
    db.query(models.AdminNotification).filter(models.AdminNotification.recipient_id.is_(None),
                                              models.AdminNotification.recipient_page_id.is_(None)).delete()
    db.commit()
    hdr = lambda e: {"Authorization": "Bearer " + auth.create_access_token({"email": e, "type": "admin"})}
    yield dict(db=db, c=TestClient(main.app), sa=hdr(sa.email), m1=hdr(m1.email), m2=hdr(m2.email),
               m1_id=m1.id, m2_id=m2.id, page=page)
    db.rollback()
    db.query(models.AdminNotification).filter(models.AdminNotification.recipient_id.is_(None),
                                              models.AdminNotification.recipient_page_id.is_(None)).delete()
    db.delete(db.get(models.Page, page.id))
    db.query(models.Admin).filter(models.Admin.id.in_([sa.id, m1.id, m2.id])).delete(synchronize_session=False)
    db.commit()
    db.close()


def _raise(db, who=None, key="k1", **kw):
    args = dict(kind="test_kind", category="meta", severity="warning", label="Meta disconnected",
                title="Shop · Meta disconnected", link="/console/pages", dedupe_key=key)
    args.update(kw)
    ns.raise_notice(db, who or ADMIN, **args)


def _list(w, who="sa", **params):
    qs = "&".join(f"{k}={v}" for k, v in params.items())
    return w["c"].get(f"/api/{'admin' if who == 'sa' else 'manager'}/notifications?{qs}", headers=w[who]).json()["data"]


def test_one_line_per_problem_then_resolved_into_history(world):
    db = world["db"]
    _raise(db, page=world["page"], details={"Error": "token expired"})
    _raise(db, page=world["page"])
    _raise(db, page=world["page"])
    data = _list(world)
    assert data["total"] == 1
    n = data["items"][0]
    assert n["occurrences"] == 3 and n["page_name"] == world["page"].page_name and n["details"]["Error"] == "token expired"
    assert n["category"] == "meta" and n["severity"] == "warning" and not n["read"] and not n["resolved"]
    ns.resolve(db, ADMIN, "k1", "Reconnected")
    n = _list(world)["items"][0]
    assert n["resolved"] and n["details"]["Outcome"] == "Reconnected"
    assert _list(world, status="open")["total"] == 0 and _list(world, status="resolved")["total"] == 1
    _raise(db)                                              # the same problem after it was resolved: a new line
    assert _list(world)["total"] == 2 and _list(world, status="open")["total"] == 1


def test_bell_counts_unread_open_lines_and_read_clears_them(world):
    db, c = world["db"], world["c"]
    for i in range(7):
        _raise(db, key=f"b{i}", severity="info", category="system")
    s = c.get("/api/admin/notifications/summary", headers=world["sa"]).json()["data"]
    assert s["unread"] == 7 and len(s["items"]) == 5                      # the bell shows the newest 5
    first = s["items"][0]["id"]
    assert c.post("/api/admin/notifications/read", json={"ids": [first]}, headers=world["sa"]).json()["data"]["updated"] == 1
    assert c.get("/api/admin/notifications/summary", headers=world["sa"]).json()["data"]["unread"] == 6
    assert c.post("/api/admin/notifications/read", json={"all": True}, headers=world["sa"]).json()["data"]["updated"] == 6
    assert c.get("/api/admin/notifications/summary", headers=world["sa"]).json()["data"]["unread"] == 0
    assert _list(world)["total"] == 7                                       # read lines stay on the page
    _raise(db, key="b0", severity="info", category="system")               # it happened again: unread again
    assert c.get("/api/admin/notifications/summary", headers=world["sa"]).json()["data"]["unread"] == 1


def test_filters_search_and_paging(world):
    db = world["db"]
    _raise(db, key="m", category="meta", severity="critical", title="Alpha shop · Meta disconnected")
    _raise(db, key="s", category="subscription", severity="warning", title="Beta shop · Plan ends in 2 days")
    _raise(db, key="a", category="ai", severity="critical", title="AI API: no credit")
    assert _list(world, category="ai")["total"] == 1
    assert _list(world, severity="critical")["total"] == 2
    assert _list(world, q="beta")["items"][0]["category"] == "subscription"
    p1 = _list(world, limit=2, offset=0)
    p2 = _list(world, limit=2, offset=2)
    assert p1["total"] == 3 and len(p1["items"]) == 2 and len(p2["items"]) == 1
    assert {i["id"] for i in p1["items"]}.isdisjoint({i["id"] for i in p2["items"]})
    assert world["c"].get("/api/admin/notifications?category=nonsense", headers=world["sa"]).status_code == 422


def test_bulk_delete_and_clear_all(world):
    db, c = world["db"], world["c"]
    for i in range(4):
        _raise(db, key=f"d{i}")
    ids = [i["id"] for i in _list(world)["items"]]
    assert c.post("/api/admin/notifications/delete", json={"ids": ids[:2]}, headers=world["sa"]).json()["data"]["deleted"] == 2
    assert _list(world)["total"] == 2
    assert c.delete("/api/admin/notifications", headers=world["sa"]).json()["data"]["deleted"] == 2
    assert _list(world)["total"] == 0


def test_bells_are_kept_apart(world):
    db, c = world["db"], world["c"]
    _raise(db, key="adm")
    _raise(db, ns.manager(world["m1_id"]), key="m1")
    _raise(db, ns.page_owner(world["page"].id), key="pg")
    assert _list(world)["total"] == 1 and _list(world)["items"][0]["title"].startswith("Shop")
    mine = _list(world, "m1")
    assert mine["total"] == 1 and _list(world, "m2")["total"] == 0
    nid = mine["items"][0]["id"]
    assert c.post("/api/manager/notifications/delete", json={"ids": [nid]}, headers=world["m2"]).json()["data"]["deleted"] == 0
    assert c.post("/api/manager/notifications/read", json={"ids": [nid]}, headers=world["m2"]).json()["data"]["updated"] == 0
    assert c.delete(f"/api/manager/notifications/{nid}", headers=world["m2"]).status_code == 404
    assert c.post("/api/admin/notifications/read", json={"all": True}, headers=world["sa"]).json()["data"]["updated"] == 1
    assert _list(world, "m1", unread="true")["total"] == 1                 # the super admin's read-all is theirs only
    assert c.get("/api/manager/notifications/summary", headers=world["sa"]).status_code == 403
    assert c.get("/api/admin/notifications/summary", headers=world["m1"]).status_code == 403


def test_history_is_kept_30_days(world):
    db = world["db"]
    _raise(db, key="old")
    _raise(db, key="new")
    db.query(models.AdminNotification).filter_by(dedupe_key="old").update(
        {"updated_at": datetime.utcnow() - timedelta(days=31)})
    db.commit()
    data = _list(world)
    assert data["total"] == 1 and data["items"][0]["details"] == {}


def test_a_writer_never_breaks_its_caller(world, monkeypatch):
    from app.integrations import notify_bus
    monkeypatch.setattr(notify_bus, "_r", lambda: (_ for _ in ()).throw(RuntimeError("redis down")))
    _raise(world["db"], key="x")                                            # no exception
    assert _list(world)["total"] == 1
    ns.raise_notice(world["db"], ADMIN, kind="k", category="meta", severity="info", label="x" * 500,   # too long: DB error
                    title="t", link="/")
    assert _list(world)["total"] == 1                                        # nothing half-written, no exception
