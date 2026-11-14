"""The live inbox store: caps, the 24-hour expiry shared by everything of a customer, duplicate message
ids, the owner's hold and pause, and delete. Needs the local test Redis."""
import uuid

import pytest

try:
    from app.integrations import chat_memory, live_inbox as inbox
    chat_memory.client().ping()
    OK = True
except Exception:  # noqa: BLE001
    OK = False

pytestmark = pytest.mark.skipif(not OK, reason="needs the local test Redis")


@pytest.fixture()
def page():
    pid = uuid.uuid4()
    yield pid
    inbox.purge_page(pid)


def test_a_customer_message_creates_the_customer(page):
    assert inbox.add_message(page, "c1", "customer", "hello", mid="m1")
    chat = inbox.get_chat(page, "c1")
    assert [m["who"] for m in chat["messages"]] == ["customer"]
    assert [c["psid"] for c in inbox.list_customers(page)] == ["c1"]


def test_replies_need_a_customer_who_is_still_here(page):
    assert not inbox.add_message(page, "ghost", "auto", "hi")
    assert inbox.get_chat(page, "ghost") is None


def test_writers_are_kept_in_order(page):
    inbox.add_message(page, "c1", "customer", "q", mid="a")
    inbox.add_message(page, "c1", "auto", "bot answer")
    inbox.add_message(page, "c1", "owner_panel", "from the panel")
    inbox.add_message(page, "c1", "owner_messenger", "typed in messenger", mid="e1")
    assert [m["who"] for m in inbox.get_chat(page, "c1")["messages"]] == [
        "customer", "auto", "owner_panel", "owner_messenger"]


def test_a_repeated_message_id_is_recorded_once(page):
    inbox.add_message(page, "c1", "customer", "hi", mid="x")
    assert not inbox.add_message(page, "c1", "auto", "again", mid="x")
    assert len(inbox.get_chat(page, "c1")["messages"]) == 1


def test_only_the_newest_messages_and_customers_are_kept(page):
    for i in range(inbox.MAX_MESSAGES + 5):
        inbox.add_message(page, "c1", "customer", f"m{i}")
    msgs = inbox.get_chat(page, "c1")["messages"]
    assert len(msgs) == inbox.MAX_MESSAGES and msgs[-1]["text"] == f"m{inbox.MAX_MESSAGES + 4}"
    for i in range(inbox.MAX_CUSTOMERS + 3):
        inbox.add_message(page, f"u{i}", "customer", "hi")
    listed = inbox.list_customers(page)
    assert len(listed) == inbox.MAX_CUSTOMERS
    assert inbox.get_chat(page, "c1") is None            # the oldest customer was erased completely


def test_long_text_is_cut(page):
    inbox.add_message(page, "c1", "customer", "x" * 5000)
    assert len(inbox.get_chat(page, "c1")["messages"][0]["text"]) == inbox.MAX_TEXT_CHARS


def test_everything_of_a_customer_expires_24_hours_after_their_last_message(page):
    inbox.add_message(page, "c1", "customer", "hi")
    inbox.set_name(page, "c1", "Rahim")
    inbox.pause(page, "c1", 30)
    r = chat_memory.client()
    base = f"inbox:v1:{page}:c1"
    for key in (f"{base}:m", f"{base}:h"):
        assert 23 * 3600 < r.ttl(key) <= 24 * 3600
    inbox.add_message(page, "c1", "auto", "bot reply")      # a reply does not extend the 24 hours
    assert r.ttl(f"{base}:h") <= 24 * 3600


def test_hold_and_pause_silence_the_bot_and_resume_ends_both(page, monkeypatch):
    inbox.add_message(page, "c1", "customer", "hi")
    assert not inbox.bot_is_silenced(page, "c1")
    inbox.hold(page, "c1")
    assert inbox.bot_is_silenced(page, "c1")
    clock = [inbox._now()]
    monkeypatch.setattr(inbox, "_now", lambda: clock[0] + inbox.HOLD_SECONDS + 1)
    assert not inbox.bot_is_silenced(page, "c1")             # the minute is over
    monkeypatch.undo()
    inbox.pause(page, "c1", 30)
    chat = inbox.get_chat(page, "c1")
    assert chat["paused_until"] is not None and inbox.bot_is_silenced(page, "c1")
    inbox.resume(page, "c1")
    assert not inbox.bot_is_silenced(page, "c1")
    assert inbox.get_chat(page, "c1")["paused_until"] is None


def test_pause_lengths_are_limited_to_the_offered_ones(page):
    inbox.add_message(page, "c1", "customer", "hi")
    with pytest.raises(ValueError):
        inbox.pause(page, "c1", 45)


def test_delete_removes_everything_of_the_customer(page):
    inbox.add_message(page, "c1", "customer", "hi")
    inbox.set_name(page, "c1", "Rahim")
    inbox.pause(page, "c1", 15)
    inbox.delete_customer(page, "c1")
    assert inbox.get_chat(page, "c1") is None
    assert inbox.list_customers(page) == []
    assert not inbox.bot_is_silenced(page, "c1")


def test_pause_and_hold_do_nothing_for_a_customer_who_is_gone(page):
    assert not inbox.pause(page, "nobody", 30)
    assert not inbox.hold(page, "nobody")


def test_the_name_and_picture_address_are_kept_with_the_customer_and_expire_with_it(page):
    inbox.add_message(page, "c1", "customer", "hi")
    assert inbox.needs_name(page, "c1")
    inbox.set_name(page, "c1", "Rahim Uddin", "https://scontent.example/p.jpg")
    chat = inbox.get_chat(page, "c1")
    assert chat["name"] == "Rahim Uddin" and chat["picture"] == "https://scontent.example/p.jpg"
    assert not inbox.needs_name(page, "c1")
    assert 23 * 3600 < chat_memory.client().ttl(f"inbox:v1:{page}:c1:h") <= 24 * 3600


def test_a_lookup_that_gave_nothing_is_not_repeated(page):
    inbox.add_message(page, "c1", "customer", "hi")
    inbox.set_name(page, "c1", None, None)
    chat = inbox.get_chat(page, "c1")
    assert chat["name"] is None and chat["picture"] is None and not inbox.needs_name(page, "c1")
