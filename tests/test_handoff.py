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


# ── detection: bad pairs, the "fit" field, and what the customer is told ──────────────────────

def _sent(monkeypatch):
    sent = []

    async def fake(psid, text, page_id, token):
        sent.append(text)
    monkeypatch.setattr("app.modules.bot.services.ai.handoff.send_text_message", fake)
    monkeypatch.setattr("app.modules.bot.services.ai.executor.send_text_message", fake)
    return sent


def test_bad_pair_counter():
    from app.integrations import customer_behavior as b
    pid = uuid.uuid4()
    assert b.pair(pid, "x", True, "price?") == (1, 1)
    assert b.pair(pid, "x", False, "ok thanks") == (1, 0)           # a good turn ends the streak, not the total
    assert b.pair(pid, "x", True, "size?") == (2, 1)
    assert b.pair(pid, "x", False, "size?") == (3, 2)               # the same message again counts as bad
    assert b.pairs_limit_reached(5, 0) and b.pairs_limit_reached(2, 3) and not b.pairs_limit_reached(4, 2)
    b.forget(pid, "x")
    assert b.pair(pid, "x", False, "hello") == (0, 0)
    b.forget(pid, "x")


def test_the_ai_fit_field_is_read():
    from app.modules.bot.services.ai import decision as d
    ok = d.parse('{"action":"ask_clarify","say":"কোনটি?"}', set(), [])
    poor = d.parse('{"action":"ask_clarify","say":"কোনটি?","fit":"poor"}', set(), [])
    assert ok.fit is True and poor.fit is False


def test_bad_pairs_hand_the_customer_to_an_expert(world, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from app.modules.bot.services.ai import engine
    db, page, *_ = world
    sent = _sent(monkeypatch)

    async def run(bad, text):
        return await engine._count_pair(db, page, "talker", "meta-page", "token", text, bad)

    # three bad pairs in a row already hand over; the count then starts over (the 4th is the first of a new count)
    results = [asyncio.run(run(True, f"question {i}")) for i in range(1, 5)]
    assert results == [False, False, True, False]
    handed = flag_service.handoff_active(db, page.id, "talker")
    assert handed and len(sent) == 1 and "বিশেষজ্ঞ" in sent[0]
    row = db.query(models.FlaggedCustomer).filter_by(page_id=page.id, psid="talker").one()
    assert row.note == "bad_pairs" and row.source == "handoff"
    # the customer's message the bot could not answer is in the failed-question log
    assert db.query(models.HandoffLog).filter_by(page_id=page.id, reason="bad_pairs").count() == 1


def test_contact_complaint_and_identity_questions(world, monkeypatch):
    import asyncio
    from app.modules.bot.services.ai import executor
    from app.modules.bot.services.ai.decision import Decision
    db, page, *_ = world
    sent = _sent(monkeypatch)
    page.business_profile = None

    def run(action, text, psid):
        return asyncio.run(executor.execute(db=db, page=page, session_row=None, psid=psid, page_id="m", access_token="t",
                                            decision=Decision(action=action), products={}, text=text, is_new_session=False))

    run("identity_probe", "tumi ki robot?", "p-identity")
    assert flag_service.handoff_active(db, page.id, "p-identity")
    assert "অর্ডারে সাহায্য" in sent[-1] and "বট" not in sent[-1] and "AI" not in sent[-1]
    run("complaint", "taka ferot chai", "p-nophone")                  # no contact number: an expert follows
    assert flag_service.handoff_active(db, page.id, "p-nophone") and "বিশেষজ্ঞ" in sent[-1]
    # with a contact number the customer is asked to call it, in the expert's words, and no handoff starts
    profile = models.BusinessProfile(page_id=page.id, contact_phone="01712345678")
    db.add(profile)
    db.commit()
    db.refresh(page)
    run("contact_page", "order cancel koro", "p-phone")
    assert "01712345678" in sent[-1] and "বিশেষজ্ঞ" in sent[-1] and "বট" not in sent[-1]
    assert not flag_service.handoff_active(db, page.id, "p-phone")
    db.query(models.BusinessProfile).filter_by(page_id=page.id).delete()
    db.commit()


# ── the page owner pauses the bot ─────────────────────────────────────────────────────────────

def test_owner_pause_is_separate_from_the_admin_switch(world):
    db, page, c, hdr, adm = world
    assert c.get("/api/page/bot", headers=hdr).json()["data"] == {"active": False, "paused": False, "admin_enabled": False}
    page.llm_enabled = True
    db.commit()
    assert c.get("/api/page/bot", headers=hdr).json()["data"]["active"] is True
    r = c.put("/api/page/bot", json={"paused": True}, headers=hdr).json()
    assert r["data"] == {"active": False, "paused": True, "admin_enabled": True}
    db.refresh(page)
    assert page.bot_paused is True and page.llm_enabled is True        # the admin's flag is untouched
    assert c.put("/api/page/bot", json={"paused": False}, headers=hdr).json()["data"]["active"] is True


def test_paused_page_sends_one_static_message_per_six_hours():
    from app.integrations import customer_behavior as b
    pid = uuid.uuid4()
    assert b.paused_notice_due(pid, "c") is True
    assert b.paused_notice_due(pid, "c") is False
    assert b.paused_notice_due(pid, "other") is True
    b._redis().delete(b._key("paused_notice", pid, "c"), b._key("paused_notice", pid, "other"))
