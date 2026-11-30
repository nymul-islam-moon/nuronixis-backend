"""The form goes as a second message but is part of the same reply: one reply still costs one message credit."""
import asyncio

import pytest

try:
    from app.modules.bot.services.messenger import send
    OK = True
except Exception:  # noqa: BLE001
    OK = False

pytestmark = pytest.mark.skipif(not OK, reason="needs the app to import")


class _Resp:
    status_code = 200
    text = "{}"

    def json(self):
        return {"message_id": "m"}


def _run(monkeypatch, text, form, fail_first=False):
    posts, credits = [], []

    async def fake_post(url, token, payload):
        posts.append(payload["message"]["text"])
        if fail_first and len(posts) == 1:
            r = _Resp()
            r.status_code, r.text = 400, "bad"
            return r
        return _Resp()

    monkeypatch.setattr(send, "_post_with_retry", fake_post)
    monkeypatch.setattr(send, "_decrement_message_count", lambda pid: credits.append(pid))
    monkeypatch.setattr(send, "meta_error_info", lambda resp: {"code": 100, "subcode": None, "message": "bad"})
    asyncio.run(send.send_text_then_form("c1", text, form, "pg", "tok"))
    return posts, credits


def test_text_then_form_is_two_messages_and_one_credit(monkeypatch):
    posts, credits = _run(monkeypatch, "Order data", "Name: \nPhone: ")
    assert posts == ["Order data", "Name: \nPhone: "] and len(credits) == 1


def test_no_form_means_one_message(monkeypatch):
    posts, credits = _run(monkeypatch, "Only text", None)
    assert posts == ["Only text"] and len(credits) == 1


def test_the_form_is_not_sent_when_the_text_failed(monkeypatch):
    posts, credits = _run(monkeypatch, "Order data", "Name: ", fail_first=True)
    assert posts == ["Order data"] and credits == []


def test_the_owners_payment_correction_notice_also_sends_the_form_alone(monkeypatch):
    from types import SimpleNamespace
    from app.modules.bot.services import intent
    from app.modules.pages.routers import page_orders

    sent = []
    monkeypatch.setattr(intent, "meta_window_remaining_seconds", lambda db, psid, page_id: 3600)
    monkeypatch.setattr(page_orders, "send_text_from_page", lambda pid, tok, psid, text, **kw: sent.append(text))
    page = SimpleNamespace(meta_page_id="pg", meta_page_access_token="tok")
    group = SimpleNamespace(psid="c1", page_id="x", created_at=None)
    assert asyncio.run(page_orders._notify_customer(None, page, group, "Please correct the payment", form="Name: \nPhone: ")) is True
    assert sent == ["Please correct the payment", "Name: \nPhone: "]
    sent.clear()
    assert asyncio.run(page_orders._notify_customer(None, page, group, "Approved")) is True and sent == ["Approved"]
    monkeypatch.setattr(intent, "meta_window_remaining_seconds", lambda db, psid, page_id: 0)
    sent.clear()
    assert asyncio.run(page_orders._notify_customer(None, page, group, "x", form="y")) is False and sent == []


def test_an_order_older_than_24_hours_gets_no_message_but_a_newer_one_does(monkeypatch):
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    from app.modules.bot.services import intent
    from app.modules.pages.routers import page_orders

    sent = []
    monkeypatch.setattr(intent, "meta_window_remaining_seconds", lambda db, psid, page_id: 3600)
    monkeypatch.setattr(page_orders, "send_text_from_page", lambda pid, tok, psid, text, **kw: sent.append(text))
    page = SimpleNamespace(meta_page_id="pg", meta_page_access_token="tok")
    new = SimpleNamespace(psid="c1", page_id="x", created_at=datetime.utcnow() - timedelta(hours=23))
    old = SimpleNamespace(psid="c1", page_id="x", created_at=datetime.utcnow() - timedelta(hours=25))
    assert asyncio.run(page_orders._notify_customer(None, page, new, "Approved")) is True
    assert asyncio.run(page_orders._notify_customer(None, page, old, "Approved")) is False and sent == ["Approved"]
