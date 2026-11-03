"""Customers waiting for an expert: one row each, the bot silent (checkout still works), the 6-hour static
message, Done, the 24-hour end and the failed-question log. Needs the local test database."""
import uuid
from datetime import datetime, timedelta

import pytest

try:
    from fastapi.testclient import TestClient
    import app.main as main
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    from app.modules.customers.services import flag_service
    with SessionLocal() as _db:
        _db.execute(models.HandoffLog.__table__.select().limit(1))
    OK = True
except Exception:  # noqa: BLE001
    OK = False

pytestmark = pytest.mark.skipif(not OK, reason="needs the local test database")


@pytest.fixture()
def world():
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    page = models.Page(page_username=f"ho{tag}", page_password_hash=auth.hash_password("pw12345678"))
    sa = models.Admin(email=f"ho-{tag}@t.local", password=auth.hash_password("pw12345678"), full_name="sa",
                      role="super_admin", is_active=True)
    db.add_all([page, sa])
    db.commit()
    hdr = {"Authorization": "Bearer " + auth.create_access_token(
        {"page_id": str(page.id), "type": "page", "session_epoch": page.session_epoch or 0})}
    adm = {"Authorization": "Bearer " + auth.create_access_token({"email": sa.email, "type": "admin"})}
    yield db, page, TestClient(main.app), hdr, adm
    db.rollback()
    db.query(models.HandoffLog).filter_by(page_id=page.id).delete()
    db.query(models.FlaggedCustomer).filter_by(page_id=page.id).delete()
    db.query(models.Page).filter_by(id=page.id).delete()
    db.query(models.Admin).filter_by(id=sa.id).delete()
    db.commit()
    db.close()


def test_a_waiting_customer_is_silenced_but_not_blocked(world):
    db, page, c, hdr, adm = world
    assert flag_service.start_handoff(db, page.id, "cust-1", "bad_pairs", "price koto?") is True
    assert flag_service.handoff_active(db, page.id, "cust-1")
    assert not flag_service.is_flagged(db, page.id, "cust-1", count=False)    # checkout / the order form still work
    # writing again: remembered for the owner, one static message now, none for the next 6 hours
    assert flag_service.handoff_message_seen(db, page.id, "cust-1", "hello?") is False   # the wait message was just sent
    row = db.query(models.FlaggedCustomer).filter_by(page_id=page.id, psid="cust-1").one()
    assert row.last_message == "hello?" and row.source == "handoff"
    row.last_notice_at = datetime.utcnow() - timedelta(hours=7)
    db.commit()
    assert flag_service.handoff_message_seen(db, page.id, "cust-1", "anyone?") is True
    assert flag_service.handoff_message_seen(db, page.id, "cust-1", "please") is False
    # a second handoff updates the same row instead of adding one
    assert flag_service.start_handoff(db, page.id, "cust-1", "asked_person", "give me a person") is False
    assert db.query(models.FlaggedCustomer).filter_by(page_id=page.id, psid="cust-1").count() == 1


def test_owner_flag_and_restriction_are_left_alone(world):
    db, page, *_ = world
    flag_service.flag(db, page.id, days=3, note=None, psid="by-hand")
    assert flag_service.start_handoff(db, page.id, "by-hand", "bad_pairs", "x") is False
    assert not flag_service.handoff_active(db, page.id, "by-hand")
    assert flag_service.is_flagged(db, page.id, "by-hand", count=False)


def test_list_done_end_and_log(world):
    db, page, c, hdr, adm = world
    flag_service.start_handoff(db, page.id, "cust-a", "bad_pairs", "first question")
    flag_service.start_handoff(db, page.id, "cust-b", "asked_person", "second question")
    listed = c.get("/api/page/handoffs", headers=hdr).json()["data"]
    assert listed["count"] == 2 and [i["last_message"] for i in listed["items"]] == ["first question", "second question"]
    assert listed["items"][0]["minutes_left"] > 1400 and listed["items"][0]["reason"] == "bad_pairs"
    # the hand-flag list does not show waiting customers
    assert c.get("/api/page/flags", headers=hdr).json()["data"]["count"] == 0
    # Done lets the bot answer again; an unknown id is a 404
    assert c.delete(f"/api/page/handoffs/{listed['items'][0]['id']}", headers=hdr).status_code == 200
    assert not flag_service.handoff_active(db, page.id, "cust-a")
    assert c.delete(f"/api/page/handoffs/{listed['items'][0]['id']}", headers=hdr).status_code == 404
    # after 24 hours the wait ends by itself
    db.query(models.FlaggedCustomer).filter_by(page_id=page.id, psid="cust-b").update(
        {"ends_at": datetime.utcnow() - timedelta(minutes=1)})
    db.commit()
    assert not flag_service.handoff_active(db, page.id, "cust-b")
    assert c.get("/api/page/handoffs", headers=hdr).json()["data"]["count"] == 0
    # the failed-question log keeps the questions, without names or ids
    log = [i for i in c.get("/api/admin/handoff-log?limit=500", headers=adm).json()["data"]["items"]
           if i["page_id"] == str(page.id)]
    assert {i["question"] for i in log} == {"first question", "second question"}
    assert all("psid" not in i for i in log)
