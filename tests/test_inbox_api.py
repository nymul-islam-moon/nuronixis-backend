"""The page owner's Messages API: customers, a chat, replying inside 24 hours, pause, resume, delete, and a
page never seeing another page's customers. Needs the local test database and Redis."""
import uuid

import pytest

try:
    from fastapi.testclient import TestClient
    import app.main as main
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    from app.integrations import chat_memory, live_inbox as inbox, meta_graph
    with SessionLocal() as _db:
        _db.execute(models.Page.__table__.select().limit(1))
    chat_memory.client().ping()
    OK = True
except Exception:  # noqa: BLE001
    OK = False

pytestmark = pytest.mark.skipif(not OK, reason="needs the local test database and Redis")


def _make_page(db, connected=True):
    tag = uuid.uuid4().hex[:8]
    p = models.Page(page_username=f"ib{tag}", page_password_hash=auth.hash_password("pw12345678"),
                    meta_page_id=f"mp{tag}", is_meta_connected=connected, meta_page_access_token="tok")
    db.add(p)
    db.commit()
    hdr = {"Authorization": "Bearer " + auth.create_access_token(
        {"page_id": str(p.id), "type": "page", "session_epoch": p.session_epoch or 0})}
    return p, hdr


@pytest.fixture()
def world(monkeypatch):
    db = SessionLocal()
    page, hdr = _make_page(db)
    other, other_hdr = _make_page(db)
    sent = []
    monkeypatch.setattr(meta_graph, "send_text_from_page",
                        lambda pid, tok, psid, text, record_as="auto": (
                            sent.append((pid, psid, text, None)),
                            inbox.add_message(pid, psid, record_as, text, mid=f"out{len(sent)}"),
                            {"message_id": f"out{len(sent)}"})[2])
    monkeypatch.setattr(meta_graph, "get_customer_profile", lambda psid, tok: (
        {"name": "Rahim Uddin", "picture": "https://scontent.example/p.jpg"} if psid == "c1" else {"name": None, "picture": None}))
    yield db, page, hdr, other, other_hdr, TestClient(main.app), sent
    inbox.purge_page(page.meta_page_id)
    inbox.purge_page(other.meta_page_id)
    db.rollback()
    for p in (page, other):
        db.query(models.Page).filter_by(id=p.id).delete()
    db.commit()
    db.close()


def test_the_list_shows_names_and_a_label_when_meta_gives_none(world):
    db, page, hdr, _o, _oh, c, _s = world
    inbox.add_message(page.meta_page_id, "c1", "customer", "hello")
    inbox.add_message(page.meta_page_id, "c2-9876", "customer", "hi")
    items = {i["psid"]: i for i in c.get("/api/page/inbox", headers=hdr).json()["data"]["customers"]}
    assert items["c1"]["label"] == "Rahim Uddin" and items["c1"]["picture"] == "https://scontent.example/p.jpg"
    assert items["c2-9876"]["picture"] is None
    assert items["c2-9876"]["label"] == "Customer ••9876"
    assert items["c1"]["last_message"] == "hello"


def test_the_chat_labels_who_wrote_each_message(world):
    _db, page, hdr, _o, _oh, c, _s = world
    mp = page.meta_page_id
    inbox.add_message(mp, "c1", "customer", "price?")
    inbox.add_message(mp, "c1", "auto", "100 taka")
    inbox.add_message(mp, "c1", "owner_messenger", "I will call")
    chat = c.get("/api/page/inbox/c1", headers=hdr).json()["data"]
    assert [m["who"] for m in chat["messages"]] == ["customer", "auto", "owner_messenger"]


def test_a_gone_customer_is_404_and_cannot_be_answered(world):
    _db, page, hdr, _o, _oh, c, sent = world
    assert c.get("/api/page/inbox/nobody", headers=hdr).status_code == 404
    r = c.post("/api/page/inbox/nobody/reply", json={"text": "hello"}, headers=hdr)
    assert r.status_code == 409 and sent == []


def test_a_reply_is_sent_without_a_tag_recorded_and_holds_the_bot(world):
    _db, page, hdr, _o, _oh, c, sent = world
    mp = page.meta_page_id
    inbox.add_message(mp, "c1", "customer", "is it fresh?")
    r = c.post("/api/page/inbox/c1/reply", json={"text": "  yes, today's  "}, headers=hdr)
    assert r.status_code == 200
    assert sent == [(mp, "c1", "yes, today's", None)]
    chat = r.json()["data"]
    assert chat["messages"][-1]["who"] == "owner_panel" and chat["silenced_until"]
    assert inbox.bot_is_silenced(mp, "c1")


def test_a_blank_or_too_long_reply_is_refused(world):
    _db, page, hdr, _o, _oh, c, sent = world
    inbox.add_message(page.meta_page_id, "c1", "customer", "hi")
    assert c.post("/api/page/inbox/c1/reply", json={"text": "   "}, headers=hdr).status_code == 422
    assert c.post("/api/page/inbox/c1/reply", json={"text": "x" * 1001}, headers=hdr).status_code == 422
    assert sent == []


def test_pause_offers_only_the_listed_lengths_and_resume_clears_it(world):
    _db, page, hdr, _o, _oh, c, _s = world
    mp = page.meta_page_id
    inbox.add_message(mp, "c1", "customer", "hi")
    assert c.post("/api/page/inbox/c1/pause", json={"minutes": 45}, headers=hdr).status_code == 422
    r = c.post("/api/page/inbox/c1/pause", json={}, headers=hdr)          # default 30 minutes
    assert r.status_code == 200 and r.json()["data"]["paused_until"] and inbox.bot_is_silenced(mp, "c1")
    r = c.post("/api/page/inbox/c1/resume", headers=hdr)
    assert r.json()["data"]["paused_until"] is None and not inbox.bot_is_silenced(mp, "c1")


def test_delete_removes_the_conversation(world):
    _db, page, hdr, _o, _oh, c, _s = world
    inbox.add_message(page.meta_page_id, "c1", "customer", "hi")
    assert c.delete("/api/page/inbox/c1", headers=hdr).status_code == 200
    assert c.get("/api/page/inbox/c1", headers=hdr).status_code == 404
    assert c.get("/api/page/inbox", headers=hdr).json()["data"]["customers"] == []


def test_a_page_never_sees_or_touches_another_pages_customers(world):
    _db, page, hdr, other, other_hdr, c, sent = world
    inbox.add_message(page.meta_page_id, "c1", "customer", "secret")
    assert c.get("/api/page/inbox", headers=other_hdr).json()["data"]["customers"] == []
    assert c.get("/api/page/inbox/c1", headers=other_hdr).status_code == 404
    assert c.post("/api/page/inbox/c1/reply", json={"text": "hi"}, headers=other_hdr).status_code == 409
    assert c.delete("/api/page/inbox/c1", headers=other_hdr).status_code == 200      # nothing of theirs to delete
    assert c.get("/api/page/inbox/c1", headers=hdr).status_code == 200 and sent == []


def test_a_disconnected_page_is_told_to_connect(world):
    db, _page, _h, _o, _oh, c, _s = world
    p, hdr = _make_page(db, connected=False)
    try:
        r = c.get("/api/page/inbox", headers=hdr)
        assert r.status_code == 409 and "Connect" in r.json()["message"]
    finally:
        db.query(models.Page).filter_by(id=p.id).delete()
        db.commit()


def test_a_page_must_be_logged_in(world):
    assert world[5].get("/api/page/inbox").status_code in (401, 403)


def test_owner_typing_and_seen_reach_messenger_once_in_a_while_and_only_inside_24_hours(world, monkeypatch):
    _db, page, hdr, _o, other_hdr, c, _s = world
    actions = []
    monkeypatch.setattr(meta_graph, "send_sender_action",
                        lambda pid, tok, psid, action: actions.append((pid, psid, action)) or True)
    mp = page.meta_page_id
    inbox.add_message(mp, "c1", "customer", "price?")
    assert c.post("/api/page/inbox/c1/typing", json={"on": True}, headers=hdr).json()["data"]["sent"] is True
    assert c.post("/api/page/inbox/c1/typing", json={"on": True}, headers=hdr).json()["data"]["sent"] is False  # a moment ago
    assert c.post("/api/page/inbox/c1/typing", json={"on": False}, headers=hdr).json()["data"]["sent"] is True
    assert c.post("/api/page/inbox/c1/seen", headers=hdr).json()["data"]["sent"] is True
    assert c.post("/api/page/inbox/c1/seen", headers=hdr).json()["data"]["sent"] is False             # once per 10 s
    assert actions == [(mp, "c1", "typing_on"), (mp, "c1", "typing_off"), (mp, "c1", "mark_seen")]
    # a customer who is gone (outside 24 hours) and another Page's customer get nothing
    assert c.post("/api/page/inbox/nobody/typing", json={"on": True}, headers=hdr).json()["data"]["sent"] is False
    assert c.post("/api/page/inbox/c1/typing", json={"on": True}, headers=other_hdr).json()["data"]["sent"] is False
    assert len(actions) == 3


def test_send_sender_action_is_best_effort(monkeypatch):
    class Boom:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, *a, **k): raise RuntimeError("network down")
    monkeypatch.setattr(meta_graph.httpx, "Client", Boom)
    assert meta_graph.send_sender_action("p", "t", "c", "typing_on") is False
    with pytest.raises(ValueError):
        meta_graph.send_sender_action("p", "t", "c", "dance")
