"""Manager role: who can reach what, and what a request does.

Runs against the local test database (DATABASE_URL); skipped when there is none."""
import uuid

import pytest

try:
    from fastapi.testclient import TestClient
    import app.main as main
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    with SessionLocal() as _db:
        _db.execute(models.Admin.__table__.select().limit(1))
    DB_OK = True
except Exception:  # noqa: BLE001
    DB_OK = False

pytestmark = pytest.mark.skipif(not DB_OK, reason="needs the local test database")


def _tok(email):
    return {"Authorization": "Bearer " + auth.create_access_token({"email": email, "type": "admin"})}


@pytest.fixture()
def world():
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    mk = lambda role, n: models.Admin(email=f"{n}-{tag}@t.local", password=auth.hash_password("pw12345678"),
                                      full_name=f"{n} {tag}", role=role, is_active=True)
    sa, m1, m2 = mk("super_admin", "sa"), mk("manager", "m1"), mk("manager", "m2")
    db.add_all([sa, m1, m2])
    db.commit()
    made = {"admins": [sa.id, m1.id, m2.id], "pages": [], "packs": []}
    ctx = dict(db=db, tag=tag, sa=_tok(sa.email), m1=_tok(m1.email), m2=_tok(m2.email),
               m1_id=m1.id, m2_id=m2.id, made=made, c=TestClient(main.app))
    yield ctx
    db.rollback()
    for pid in made["pages"]:
        db.query(models.BusinessProfile).filter_by(page_id=pid).delete()
        db.query(models.ManagerRequest).filter_by(page_id=pid).delete()
        db.query(models.PageAccount).filter_by(page_id=pid).delete()
        pg = db.get(models.Page, pid)
        if pg:
            db.delete(pg)
    db.commit()
    for k in made["packs"]:
        db.query(models.BundlePack).filter_by(code=k).delete()
    db.query(models.Admin).filter(models.Admin.id.in_(made["admins"])).delete(synchronize_session=False)
    db.commit()
    db.close()


def _register(w, who, name):
    r = w["c"].post("/api/manager/pages", json={"page_username": f"u{name}{w['tag']}", "page_password": "pw12345678"},
                    headers=w[who])
    assert r.status_code == 200, r.text
    pid = uuid.UUID(r.json()["data"]["page_id"])
    w["made"]["pages"].append(pid)
    return pid


def test_roles_are_walled_off(world):
    w, c = world, world["c"]
    assert c.get("/api/admin/pages", headers=w["m1"]).status_code == 403          # manager cannot use the admin API
    assert c.get("/api/admin/managers", headers=w["m1"]).status_code == 403
    assert c.get("/api/manager/pages", headers=w["sa"]).status_code == 403        # super admin has the admin panel
    assert c.get("/api/admin/pages", headers=w["sa"]).status_code == 200
    assert c.get("/api/manager/pages").status_code in (401, 403)


def test_manager_sees_only_own_pages(world):
    w, c = world, world["c"]
    pid = _register(w, "m1", "a")
    assert [p["id"] for p in c.get("/api/manager/pages", headers=w["m1"]).json()["data"]["items"]] == [str(pid)]
    assert c.get("/api/manager/pages", headers=w["m2"]).json()["data"]["pagination"]["count"] == 0
    for path in (f"/api/manager/pages/{pid}", f"/api/manager/pages/{pid}/products"):
        assert c.get(path, headers=w["m2"]).status_code == 404                     # looks like it does not exist
        assert c.get(path, headers=w["m1"]).status_code == 200
    detail = c.get(f"/api/manager/pages/{pid}", headers=w["m1"]).json()["data"]
    assert not {"meta_page_access_token", "page_password_hash", "cost", "profit"} & set(detail)


def test_admin_registration_needs_a_manager(world):
    w, c = world, world["c"]
    body = {"page_username": f"adm{w['tag']}", "page_password": "pw12345678"}
    assert c.post("/api/admin/pages", json=body, headers=w["sa"]).status_code == 400
    r = c.post("/api/admin/pages", json={**body, "manager_id": str(w["m1_id"])}, headers=w["sa"])
    assert r.status_code == 200, r.text
    w["made"]["pages"].append(uuid.UUID(str(r.json()["data"]["page_id"])))
    row = [p for p in c.get("/api/admin/pages", headers=w["sa"]).json()["data"]["items"] if p["page_username"] == body["page_username"]][0]
    assert row["manager_id"] == str(w["m1_id"])


def test_disabled_manager_is_locked_out(world):
    w, c = world, world["c"]
    assert c.put(f"/api/admin/managers/{w['m1_id']}", json={"is_active": False}, headers=w["sa"]).status_code == 200
    assert c.get("/api/manager/me", headers=w["m1"]).status_code == 401


def test_requests_need_approval(world, monkeypatch):
    from app.core.settings import settings
    for k, v in (("SERVER_CORES", 8), ("SERVER_SIZE_GB", 64.0), ("SERVER_PRICE_BDT", 5000), ("SERVER_DURATION_DAYS", 30)):
        monkeypatch.setattr(settings, k, v)          # the plan-capacity gate needs a configured server
    w, c, db = world, world["c"], world["db"]
    pid = _register(w, "m1", "r")
    code = f"t{w['tag']}"
    db.add(models.BundlePack(code=code, name="Test", price_bdt=500, duration_days=30, base_messages=1000,
                             max_products=50, msg_per_skipped_product=0, is_active=True, show_on_home=False))
    db.commit()
    w["made"]["packs"].append(code)
    url = f"/api/manager/pages/{pid}/requests"
    bad = {"kind": "subscription_assign", "data": {"bundle_pack_code": "nope", "selected_products": 10,
           "payment_method": "bkash", "payment_ref": "TX123456", "amount_paid_bdt": 500}}
    assert c.post(url, json=bad, headers=w["m1"]).status_code == 400              # unknown plan
    good = {"kind": "subscription_assign", "data": {"bundle_pack_code": code,
            "payment_method": "bkash", "payment_ref": f"TX{w['tag']}", "amount_paid_bdt": 500}}
    assert c.post(url, json={**good, "data": {**good["data"], "payment_ref": ""}}, headers=w["m1"]).status_code == 400
    assert c.post(url, json=good, headers=w["m2"]).status_code == 404              # not their Page
    r = c.post(url, json=good, headers=w["m1"])
    assert r.status_code == 200, r.text
    rid = r.json()["data"]["id"]
    assert c.post(url, json=good, headers=w["m1"]).status_code in (400, 409)       # duplicate id / pending
    assert c.post(f"/api/admin/manager-requests/{rid}/approve", headers=w["m1"]).status_code == 403
    page = c.get(f"/api/manager/pages/{pid}", headers=w["m1"]).json()["data"]
    assert page["subscription"]["days_left"] == 0                                  # nothing happened yet
    ok = c.post(f"/api/admin/manager-requests/{rid}/approve", headers=w["sa"])
    assert ok.status_code == 200, ok.text
    page = c.get(f"/api/manager/pages/{pid}", headers=w["m1"]).json()["data"]
    assert page["subscription"]["days_left"] >= 29 and page["subscription"]["pack"] == "Test"
    assert page["subscription"]["products_total"] == 50                             # the whole package allowance, no count asked
    assert c.post(f"/api/admin/manager-requests/{rid}/approve", headers=w["sa"]).status_code == 409


def test_delete_is_a_request(world):
    w, c, db = world, world["c"], world["db"]
    pid = _register(w, "m1", "d")
    assert c.delete(f"/api/manager/pages/{pid}", headers=w["m1"]).status_code in (404, 405)   # there is no delete route
    r = c.post(f"/api/manager/pages/{pid}/requests", json={"kind": "page_delete", "data": {"note": "left us"}},
               headers=w["m1"])
    assert r.status_code == 200
    rid = r.json()["data"]["id"]
    assert c.post(f"/api/admin/manager-requests/{rid}/reject", json={"note": "keep it"}, headers=w["sa"]).status_code == 200
    mine = c.get("/api/manager/requests", headers=w["m1"]).json()["data"]["items"]
    assert mine[0]["status"] == "rejected" and mine[0]["note"] == "keep it"
    assert db.get(models.Page, pid) is not None
    r = c.post(f"/api/manager/pages/{pid}/requests", json={"kind": "page_delete", "data": {}}, headers=w["m1"])
    assert c.post(f"/api/admin/manager-requests/{r.json()['data']['id']}/approve", headers=w["sa"]).status_code == 200
    db.expire_all()
    assert db.get(models.Page, pid) is None                                        # only now is it gone


def test_manager_password_and_profile(world):
    w, c = world, world["c"]
    assert c.post("/api/manager/me/password", json={"current_password": "wrong", "new_password": "newpass123"}, headers=w["m1"]).status_code == 403
    assert c.post("/api/manager/me/password", json={"current_password": "pw12345678", "new_password": "short"}, headers=w["m1"]).status_code == 400
    assert c.post("/api/manager/me/password", json={"current_password": "pw12345678", "new_password": "newpass123"}, headers=w["m1"]).status_code == 200
    assert c.put("/api/manager/me", json={"full_name": "New Name", "phone": "01711111111"}, headers=w["m1"]).json()["data"]["full_name"] == "New Name"


def test_manager_sees_the_page_photo_field(world):
    w, c = world, world["c"]
    pid = _register(w, "m1", "p")
    row = c.get("/api/manager/pages", headers=w["m1"]).json()["data"]["items"][0]
    assert "profile_picture_url" in row                                             # None until the Page is connected
    assert "profile_picture_url" in c.get(f"/api/manager/pages/{pid}", headers=w["m1"]).json()["data"]


def test_qa_token_can_read_the_manager_panel_but_not_write(world):
    from app.modules.ops.services import token_service
    w, c, db = world, world["c"], world["db"]
    pid = _register(w, "m1", "q")
    page_no_mgr = models.Page(page_username=f"nm{w['tag']}", page_password_hash="x", is_meta_connected=False)
    db.add(page_no_mgr); db.commit(); w["made"]["pages"].append(page_no_mgr.id)
    tok, raw = token_service.create(db, "t", "qa", 1, page_id=pid)
    tok2, raw2 = token_service.create(db, "t2", "qa", 1, page_id=page_no_mgr.id)
    h = {"Authorization": f"Bearer {raw}"}
    r = c.get("/api/manager/pages", headers=h)
    assert r.status_code == 200 and [p["id"] for p in r.json()["data"]["items"]] == [str(pid)]    # the owning manager's view
    assert c.get(f"/api/manager/pages/{pid}", headers=h).status_code == 200
    assert c.post("/api/manager/pages", json={"page_username": "zz", "page_password": "pw12345678"}, headers=h).status_code == 403
    assert c.post(f"/api/manager/pages/{pid}/requests", json={"kind": "page_delete", "data": {}}, headers=h).status_code == 403
    assert c.get("/api/manager/pages", headers={"Authorization": f"Bearer {raw2}"}).status_code == 403   # a Page with no manager
    db.query(models.OpsToken).filter(models.OpsToken.id.in_([tok.id, tok2.id])).delete(synchronize_session=False)
    db.commit()


def test_manager_can_check_the_connection_of_own_page_only(world):
    w, c = world, world["c"]
    pid = _register(w, "m1", "c")
    r = c.get(f"/api/manager/pages/{pid}/connection", headers=w["m1"])
    assert r.status_code == 200 and r.json()["data"]["status"] == "not_connected"      # no Meta call for an unconnected Page
    assert set(r.json()["data"]) == {"status", "message"}                              # no token details
    assert c.get(f"/api/manager/pages/{pid}/connection", headers=w["m2"]).status_code == 404
    meta = c.get(f"/api/manager/pages/{pid}/meta-data", headers=w["m1"]).json()["data"]
    assert meta["dashboard_url"] is None and meta["page_url"] is None      # not connected: nothing to open
    assert c.get(f"/api/admin/pages/{pid}/verify-meta", headers=w["sa"]).status_code in (404, 405)   # the old check is gone


def test_deleting_a_manager_keeps_their_pages_unassigned_and_locks_them_out(world):
    w, c, db = world, world["c"], world["db"]
    pid = _register(w, "m1", "d")
    r = c.delete(f"/api/admin/managers/{w['m1_id']}", headers=w["sa"])
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {"id": str(w["m1_id"]), "deleted": True, "pages_unassigned": 1}
    assert "1 Page now has no manager" in r.json()["message"]
    db.expire_all()
    page = db.get(models.Page, pid)
    assert page is not None and page.manager_id is None                       # the Page is still there
    assert c.get("/api/manager/me", headers=w["m1"]).status_code in (401, 403)  # the deleted manager is locked out
    assert str(w["m1_id"]) not in [m["id"] for m in c.get("/api/admin/managers", headers=w["sa"]).json()["data"]["items"]]
    assert c.get("/api/manager/me", headers=w["m2"]).status_code == 200      # other managers are untouched


def test_only_a_manager_can_be_deleted_and_only_by_the_super_admin(world):
    w, c, db = world, world["c"], world["db"]
    sa_id = db.query(models.Admin).filter(models.Admin.role == "super_admin", models.Admin.email.like(f"sa-{w['tag']}%")).first().id
    assert c.delete(f"/api/admin/managers/{sa_id}", headers=w["sa"]).status_code == 404       # not yourself, not a super admin
    assert c.delete(f"/api/admin/managers/{uuid.uuid4()}", headers=w["sa"]).status_code == 404
    assert c.delete(f"/api/admin/managers/{w['m2_id']}", headers=w["m1"]).status_code == 403  # a manager cannot
    assert c.delete(f"/api/admin/managers/{w['m2_id']}").status_code in (401, 403)
    assert c.get("/api/manager/me", headers=w["m2"]).status_code == 200


def test_blank_password_generates_one_and_a_typed_one_is_kept(world):
    w, c = world, world["c"]
    for who_url, who, extra in (("/api/manager/pages", "m1", {}), ("/api/admin/pages", "sa", {"manager_id": str(w["m1_id"])})):
        name = f"gen{who}{w['tag']}"
        r = c.post(who_url, json={"page_username": name, "page_password": "  ", **extra}, headers=w[who])
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        w["made"]["pages"].append(uuid.UUID(str(data["page_id"])))
        pw = data["generated_password"]
        assert pw and len(pw) >= 12 and not set(pw) & set("0O1lI")
        page = w["db"].query(models.Page).filter_by(page_username=name).first()
        assert auth.verify_password(pw, page.page_password_hash)

        typed = f"typed{who}{w['tag']}"
        r = c.post(who_url, json={"page_username": typed, "page_password": "MyOwn-pass-1", **extra}, headers=w[who])
        data = r.json()["data"]
        w["made"]["pages"].append(uuid.UUID(str(data["page_id"])))
        assert data["generated_password"] is None
        page = w["db"].query(models.Page).filter_by(page_username=typed).first()
        assert auth.verify_password("MyOwn-pass-1", page.page_password_hash)


def test_generate_password_has_no_lookalikes():
    seen = {auth.generate_password() for _ in range(50)}
    assert len(seen) == 50 and all(len(p) == 12 and not set(p) & set("0O1lI") for p in seen)


def _bell(w):
    return w["c"].get("/api/admin/notifications?status=open", headers=w["sa"]).json()["data"]["items"]


def test_manager_request_lands_in_the_super_admin_bell_and_leaves_when_handled(world):
    w, c, db = world, world["c"], world["db"]
    db.query(models.AdminNotification).delete()
    db.commit()
    pid = _register(w, "m1", "n")
    assert _bell(w) == []
    r = c.post(f"/api/manager/pages/{pid}/requests", json={"kind": "page_delete", "data": {"note": "left us"}}, headers=w["m1"])
    rid = r.json()["data"]["id"]
    items = _bell(w)
    assert len(items) == 1 and items[0]["label"] == "Page delete request" and items[0]["ref_id"] == rid
    assert "from m1 " in items[0]["title"] and items[0]["body"] == "left us"
    assert items[0]["link"] == f"/console/requests?highlight={rid}"
    assert c.get("/api/admin/notifications", headers=w["m1"]).status_code == 403          # the bell is the super admin's
    assert c.post(f"/api/admin/manager-requests/{rid}/reject", json={"note": "keep"}, headers=w["sa"]).status_code == 200
    assert _bell(w) == []                                                                # handled: gone by itself


def test_bell_delete_one_and_clear_all_and_orphans(world):
    w, c, db = world, world["c"], world["db"]
    db.query(models.AdminNotification).delete()
    db.commit()
    for name in ("a", "b", "c"):
        pid = _register(w, "m1", f"bell{name}")
        assert c.post(f"/api/manager/pages/{pid}/requests", json={"kind": "page_delete", "data": {}}, headers=w["m1"]).status_code == 200
    items = _bell(w)
    assert len(items) == 3
    assert c.delete(f"/api/admin/notifications/{items[0]['id']}", headers=w["sa"]).status_code == 200
    assert c.delete(f"/api/admin/notifications/{items[0]['id']}", headers=w["sa"]).status_code == 404
    assert len(_bell(w)) == 2
    # a request that disappears (its Page was deleted another way) leaves no ghost in the bell
    victim = db.query(models.ManagerRequest).filter_by(id=items[1]["ref_id"]).first()
    db.delete(victim)
    db.commit()
    assert len(_bell(w)) == 1
    assert c.delete("/api/admin/notifications", headers=w["sa"]).json()["data"]["deleted"] == 2   # the open one + the resolved orphan
    assert _bell(w) == []


def test_a_notification_failure_never_breaks_the_request(world, monkeypatch):
    from app.integrations import notify_bus
    w, c = world, world["c"]
    pid = _register(w, "m1", "nf")
    monkeypatch.setattr(notify_bus, "_r", lambda: (_ for _ in ()).throw(RuntimeError("redis down")))
    r = c.post(f"/api/manager/pages/{pid}/requests", json={"kind": "page_delete", "data": {}}, headers=w["m1"])
    assert r.status_code == 200


def _mbell(w, who="m1"):
    return w["c"].get("/api/manager/notifications?status=open", headers=w[who]).json()["data"]["items"]


def test_manager_is_told_when_a_request_is_approved_or_rejected(world, monkeypatch):
    w, c, db = world, world["c"], world["db"]
    db.query(models.AdminNotification).delete()
    db.commit()
    pid = _register(w, "m1", "dec")
    assert _mbell(w) == []
    rid = c.post(f"/api/manager/pages/{pid}/requests", json={"kind": "page_delete", "data": {"note": "gone"}}, headers=w["m1"]).json()["data"]["id"]
    assert _mbell(w) == []                                                         # a request is the super admin's news, not theirs
    assert len(_bell(w)) == 1
    assert c.post(f"/api/admin/manager-requests/{rid}/reject", json={"note": "Keep this Page"}, headers=w["sa"]).status_code == 200
    mine = _mbell(w)
    assert len(mine) == 1 and mine[0]["label"] == "Request rejected" and mine[0]["kind"] == "decision_rejected"
    assert mine[0]["body"] == "Reason: Keep this Page" and "Page delete request" in mine[0]["title"]
    assert mine[0]["link"] == f"/console/requests?highlight={rid}"
    assert _bell(w) == []                                                          # and it left the super admin's bell
    assert _mbell(w, "m2") == []                                                   # another manager sees nothing
    assert c.delete(f"/api/manager/notifications/{mine[0]['id']}", headers=w["m2"]).status_code == 404   # not theirs to delete
    assert c.get("/api/manager/notifications", headers=w["sa"]).status_code == 403
    # a rejected request can be asked again; this time it is approved and the Page goes away
    rid2 = c.post(f"/api/manager/pages/{pid}/requests", json={"kind": "page_delete", "data": {}}, headers=w["m1"]).json()["data"]["id"]
    assert c.post(f"/api/admin/manager-requests/{rid2}/approve", headers=w["sa"]).status_code == 200
    labels = [n["label"] for n in _mbell(w)]
    assert labels == ["Request approved", "Request rejected"]                        # newest first, and the notice survives the Page
    approved = _mbell(w)[0]
    assert approved["link"] == "/console/pages"
    assert c.delete(f"/api/manager/notifications/{approved['id']}", headers=w["m1"]).status_code == 200
    assert c.delete("/api/manager/notifications", headers=w["m1"]).json()["data"]["deleted"] == 1
    assert _mbell(w) == []


def test_deleting_a_manager_removes_their_notifications(world):
    w, c, db = world, world["c"], world["db"]
    pid = _register(w, "m1", "gone")
    rid = c.post(f"/api/manager/pages/{pid}/requests", json={"kind": "page_delete", "data": {}}, headers=w["m1"]).json()["data"]["id"]
    c.post(f"/api/admin/manager-requests/{rid}/reject", json={"note": "no"}, headers=w["sa"])
    assert db.query(models.AdminNotification).filter_by(recipient_id=w["m1_id"]).count() == 1
    assert c.delete(f"/api/admin/managers/{w['m1_id']}", headers=w["sa"]).status_code == 200
    assert db.query(models.AdminNotification).filter_by(recipient_id=w["m1_id"]).count() == 0


def _send(w, who, pid, kind="page_delete", data=None):
    r = w["c"].post(f"/api/manager/pages/{pid}/requests", json={"kind": kind, "data": data or {}}, headers=w[who])
    assert r.status_code == 200, r.text
    return r.json()["data"]["id"]


def test_manager_cancels_a_pending_request_and_deletes_a_rejected_one(world):
    w, c, db = world, world["c"], world["db"]
    db.query(models.AdminNotification).delete()
    db.commit()
    pid = _register(w, "m1", "cx")
    rid = _send(w, "m1", pid)
    assert len(_bell(w)) == 1
    assert c.delete(f"/api/manager/requests/{rid}", headers=w["m2"]).status_code == 404       # not their request
    assert c.delete(f"/api/manager/requests/{rid}", headers=w["sa"]).status_code == 403       # the super admin decides, never cancels
    r = c.delete(f"/api/manager/requests/{rid}", headers=w["m1"])
    assert r.status_code == 200 and r.json()["data"]["cancelled"] is True and r.json()["message"] == "Request cancelled."
    assert c.get("/api/manager/requests", headers=w["m1"]).json()["data"]["items"] == []               # gone from My Requests
    assert _bell(w) == []                                                                    # and from the super admin's bell
    assert c.get("/api/admin/manager-requests?status=pending", headers=w["sa"]).json()["data"]["pending"] >= 0
    assert c.post(f"/api/admin/manager-requests/{rid}/approve", headers=w["sa"]).status_code == 404   # nothing left to approve
    assert c.delete(f"/api/manager/requests/{rid}", headers=w["m1"]).status_code == 404       # already gone
    rid2 = _send(w, "m1", pid)                                                               # the slot is free again
    assert c.post(f"/api/admin/manager-requests/{rid2}/reject", json={"note": "no"}, headers=w["sa"]).status_code == 200
    r = c.delete(f"/api/manager/requests/{rid2}", headers=w["m1"])
    assert r.status_code == 200 and r.json()["data"]["cancelled"] is False and r.json()["message"] == "Request deleted."
    assert c.get("/api/manager/requests", headers=w["m1"]).json()["data"]["items"] == []


def test_an_approved_request_cannot_be_deleted(world):
    w, c, db = world, world["c"], world["db"]
    pid = _register(w, "m1", "ap")
    rid = _send(w, "m1", pid)
    db.query(models.ManagerRequest).filter_by(id=rid).update({"status": "approved"})
    db.commit()
    assert c.delete(f"/api/manager/requests/{rid}", headers=w["m1"]).status_code == 409
    assert len(c.get("/api/manager/requests", headers=w["m1"]).json()["data"]["items"]) == 1


def test_approving_a_request_the_manager_just_cancelled_does_not_break(world, monkeypatch):
    from app.modules.admin.services import manager_request_service as mrs
    w, c, db = world, world["c"], world["db"]
    pid = _register(w, "m1", "race")
    rid = _send(w, "m1", pid, "subscription_topup",
                {"messages": 100, "payment_method": "cash", "amount_paid_bdt": 100})

    def apply_then_cancel(*a, **k):                      # the manager cancels while the approval is being applied
        c.delete(f"/api/manager/requests/{rid}", headers=w["m1"])
    monkeypatch.setattr(mrs.topup_service, "apply_topup", apply_then_cancel)
    r = c.post(f"/api/admin/manager-requests/{rid}/approve", headers=w["sa"])
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "approved"
