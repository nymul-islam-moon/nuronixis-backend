"""What reaches the owner's Messages screen: a customer's message, the bot's reply, a person's reply typed
in Messenger, and nothing for our own echoes. Needs the local test Redis."""
import asyncio
import uuid

import pytest

try:
    from app.core.settings import settings
    from app.integrations import chat_memory, live_inbox as inbox
    from app.modules.bot.services import inbox_recorder as rec
    chat_memory.client().ping()
    OK = True
except Exception:  # noqa: BLE001
    OK = False

pytestmark = pytest.mark.skipif(not OK, reason="needs the local test Redis")


@pytest.fixture()
def page():
    pid = "meta-" + uuid.uuid4().hex[:8]
    yield pid
    inbox.purge_page(pid)


def _who(page, psid="c1"):
    return [(m["who"], m["text"]) for m in inbox.get_chat(page, psid)["messages"]]


def test_customer_then_bot_then_owner_in_messenger(page):
    rec.record_customer(page, {"sender": {"id": "c1"}, "message": {"mid": "m1", "text": "hi"}})
    rec.record_bot_reply(page, "c1", "hello", "m2")
    rec.record_echo(page, {"recipient": {"id": "c1"}, "message": {"mid": "m3", "text": "I will call you", "is_echo": True}})
    assert _who(page) == [("customer", "hi"), ("auto", "hello"), ("owner_messenger", "I will call you")]


def test_an_echo_of_our_own_send_is_not_recorded_twice(page, monkeypatch):
    monkeypatch.setattr(settings, "META_APP_ID", "555")
    rec.record_customer(page, {"sender": {"id": "c1"}, "message": {"mid": "m1", "text": "hi"}})
    rec.record_bot_reply(page, "c1", "hello", "m2")
    assert rec.record_echo(page, {"recipient": {"id": "c1"}, "message": {"mid": "m2", "text": "hello", "is_echo": True, "app_id": 555}}) is None
    assert len(inbox.get_chat(page, "c1")["messages"]) == 2


def test_an_echo_from_another_app_or_a_person_counts_as_the_owner(page, monkeypatch):
    monkeypatch.setattr(settings, "META_APP_ID", "555")
    rec.record_customer(page, {"sender": {"id": "c1"}, "message": {"mid": "m1", "text": "hi"}})
    who = rec.record_echo(page, {"recipient": {"id": "c1"}, "message": {"mid": "m9", "text": "hello from me", "is_echo": True, "app_id": 263902037430900}})
    assert who == "c1" and _who(page)[-1] == ("owner_messenger", "hello from me")


def test_an_attachment_is_shown_as_a_label(page):
    rec.record_customer(page, {"sender": {"id": "c1"}, "message": {"mid": "m1", "attachments": [{"type": "image"}]}})
    assert _who(page) == [("customer", "[attachment]")]


def test_an_echo_for_a_customer_who_is_gone_is_ignored(page):
    assert rec.record_echo(page, {"recipient": {"id": "ghost"}, "message": {"mid": "m1", "text": "x", "is_echo": True}}) == "ghost"
    assert inbox.get_chat(page, "ghost") is None


def test_the_bot_tester_dry_run_is_not_recorded(page, monkeypatch):
    from app.modules.bot.services import tester_context
    from app.modules.bot.services.messenger import send
    inbox.add_message(page, "c1", "customer", "hi")
    monkeypatch.setattr(tester_context, "active", lambda: True)
    monkeypatch.setattr(tester_context, "capture_reply", lambda t: None)
    asyncio.run(send.send_text_message("c1", "dry run answer", page, "token"))
    assert _who(page) == [("customer", "hi")]


def test_the_real_send_path_records_the_bot_reply_once(page, monkeypatch):
    from app.modules.bot.services.messenger import send

    class Resp:
        status_code = 200
        text = "{}"

        def json(self):
            return {"message_id": "mid-out-1"}

    async def fake_post(url, token, payload):
        return Resp()

    monkeypatch.setattr(send, "_post_with_retry", fake_post)
    monkeypatch.setattr(send, "_decrement_message_count", lambda pid: None)
    inbox.add_message(page, "c1", "customer", "price?")
    asyncio.run(send.send_text_message("c1", "100 taka", page, "token"))
    assert _who(page) == [("customer", "price?"), ("auto", "100 taka")]


def test_pages_are_resubscribed_for_echoes_once(monkeypatch):
    from app.integrations import meta_graph
    from app.modules.pages.services import webhook_subscription_service as svc

    class P:
        def __init__(self, i):
            self.meta_page_id, self.meta_page_access_token = i, "tok"

    tag = uuid.uuid4().hex[:6]
    pages = [P(f"{tag}-a"), P(f"{tag}-b")]
    monkeypatch.setattr(svc.page_repo, "list_meta_connected", lambda db: pages)
    calls = []
    monkeypatch.setattr(meta_graph, "subscribe_page_to_webhook",
                        lambda pid, tok: (calls.append(pid) or (pid.endswith("-a"), "x")))
    first = svc.resubscribe_connected_pages()
    second = svc.resubscribe_connected_pages()
    r = chat_memory.client()
    for p in pages:
        r.delete(f"{svc._MARKER}{p.meta_page_id}")
    assert first == {"done": 1, "skipped": 0, "failed": 1}
    assert second == {"done": 0, "skipped": 1, "failed": 1}      # the failed Page is tried again, the done one is not


def test_the_profile_lookup_returns_full_name_and_an_https_picture(monkeypatch):
    from app.integrations import meta_graph
    monkeypatch.setattr(meta_graph, "_oauth_get", lambda path, params: {
        "first_name": "Rahim", "last_name": "Uddin", "profile_pic": "https://scontent.example/p.jpg"})
    assert meta_graph.get_customer_profile("c1", "tok") == {"name": "Rahim Uddin", "picture": "https://scontent.example/p.jpg"}
    monkeypatch.setattr(meta_graph, "_oauth_get", lambda path, params: {"first_name": "Rahim", "profile_pic": "http://insecure/p.jpg"})
    assert meta_graph.get_customer_profile("c1", "tok") == {"name": "Rahim", "picture": None}

    def boom(path, params):
        raise meta_graph.MetaGraphError("denied", 200)
    monkeypatch.setattr(meta_graph, "_oauth_get", boom)
    assert meta_graph.get_customer_profile("c1", "tok") == {"name": None, "picture": None}
