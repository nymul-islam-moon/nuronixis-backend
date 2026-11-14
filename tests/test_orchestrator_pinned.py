"""What the Messenger pipeline answers today, pinned message by message.

These tests run the real `process_messaging_event` against the local test database with a stand-in for
Facebook's send call and for the AI, so the pipeline can be restructured without changing a single answer.
Expected texts come from `config/bot_messages.json` (never typed here), so a wording change does not break them.
"""
import asyncio
import uuid

import pytest

try:
    from app import models
    from app.core import auth
    from app.core.database import SessionLocal
    from app.modules.bot.messages import msg
    from app.modules.bot.services.ai.engine import Outcome
    from app.modules.bot.services.messenger import orchestrator
    from app.modules.bot.services.messenger.pipeline import entry_gates, routing
    from app.modules.customers.services import flag_service
    with SessionLocal() as _db:
        _db.execute(models.Page.__table__.select().limit(1))
    OK = True
except Exception:  # noqa: BLE001
    OK = False

pytestmark = pytest.mark.skipif(not OK, reason="needs the local test database")


base = "app.modules.bot.services.messenger."


class World:
    def __init__(self, db, page, monkeypatch):
        self.db, self.page, self.sent, self.ai_calls = db, page, [], []
        self.ai = lambda text: Outcome(replied=True)         # what the AI stand-in answers
        self._n = 0

        async def fake_send(psid, text, page_id, token):
            self.sent.append(text)
            return {}

        async def fake_ai(**kw):
            self.ai_calls.append(kw["text"])
            return self.ai(kw["text"])

        stages = ("checkout_commands", "entry_gates", "links_and_media", "order_form", "routing")
        monkeypatch.setattr(base + "send.send_text_message", fake_send)      # used by send_text_then_form
        for target in ([base + "orchestrator.send_text_message"] + [f"{base}pipeline.{m}.send_text_message" for m in stages] + [
                       base + "replies.send_text_message",
                       "app.modules.bot.services.ai.executor.send_text_message",
                       "app.modules.bot.services.ai.handoff.send_text_message"]):
            monkeypatch.setattr(target, fake_send)
        monkeypatch.setattr(routing.ai_engine, "handle", fake_ai)
        self.gate = (True, "ok")
        monkeypatch.setattr(entry_gates, "_llm_gate_check", lambda db_, page_: self.gate)

    def say(self, text=None, *, psid="cust-1", attachments=None):
        self._n += 1
        message = {"mid": f"m{self._n}-{uuid.uuid4().hex[:6]}"}
        if text is not None:
            message["text"] = text
        if attachments:
            message["attachments"] = attachments
        before = len(self.sent)
        asyncio.run(orchestrator.process_messaging_event({"sender": {"id": psid}, "message": message}, self.page.meta_page_id))
        return self.sent[before:]

    def cart(self, psid="cust-1"):
        self.db.expire_all()
        row = self.db.query(models.ConversationSession).filter_by(page_id=self.page.id, psid=psid).first()
        return [(c["product_name"], c["qty"]) for c in ((row.session_context or {}).get("cart") or [])] if row else []


@pytest.fixture()
def world(monkeypatch):
    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    page = models.Page(page_username=f"op{tag}", page_password_hash=auth.hash_password("pw12345678"),
                       meta_page_id=f"mp{tag}", is_meta_connected=True, meta_page_access_token="tok", llm_enabled=True)
    db.add(page)
    db.commit()
    sugar = models.Product(page_id=page.id, product_name="Sugar", base_name="Sugar", group_key="sugar", variant_attrs={},
                           price=100, stock=9, post_link="https://www.facebook.com/shop/posts/111", review_status="live")
    db.add(sugar)
    db.add(models.ProductCode(page_id=page.id, group_key="sugar", code=101))
    db.commit()
    w = World(db, page, monkeypatch)
    yield w
    db.rollback()
    for model in (models.FlaggedCustomer, models.ConversationSession, models.ProductCode, models.Product):
        db.query(model).filter_by(page_id=page.id).delete()
    db.query(models.Page).filter_by(id=page.id).delete()
    db.commit()
    db.close()


# ── gates: who gets no answer at all ─────────────────────────────────────────────────────────

def test_bot_off_is_silent_and_never_calls_the_ai(world):
    world.page.bot_off_by = ["manager"]
    world.db.commit()
    assert world.say("hello") == [] and world.say("Place Order") == [] and world.ai_calls == []


def test_owner_flag_is_silent(world):
    flag_service.flag(world.db, world.page.id, days=3, note=None, psid="cust-1")
    assert world.say("hello") == [] and world.ai_calls == []


def test_restricted_customer_gets_the_static_notice_once(world):
    flag_service.auto_restrict(world.db, world.page.id, "cust-1")
    assert world.say("hello") == [msg.get("restricted.notice")]
    assert world.say("hello again") == [] and world.ai_calls == []


def test_waiting_customer_is_silent_but_checkout_still_works(world):
    flag_service.start_handoff(world.db, world.page.id, "cust-1", "bad_pairs", "price?")
    assert world.say("is it fresh?") == [] and world.ai_calls == []        # the wait message was just sent
    assert world.say("Sugar (2)") != [] and world.cart() == [("Sugar", 2)]  # cart lines are system commands


def test_gate_blocked_replies(world):
    world.gate = (False, "meta_disconnected")
    assert world.say("hello") == []
    world.gate = (False, "llm_disabled")
    assert world.say("hello") == [msg.get("gate.default")]


def test_too_long_messages_are_refused(world):
    assert world.say("x" * 301) == [msg.get("input.message_too_long")]
    assert world.say("x" * 3600) == [msg.get("input.message_too_long")]


def test_attachment_gets_the_text_redirect(world):
    assert world.say(None, attachments=[{"type": "image"}]) == [msg.get("attachment.redirect")]


# ── links, names, numbers ────────────────────────────────────────────────────────────────────

def test_post_links(world):
    reply = world.say("https://www.facebook.com/shop/posts/999")
    assert len(reply) == 1 and reply[0].startswith(msg.get("product.link_not_found_base"))
    reply = world.say("https://www.facebook.com/shop/posts/111")
    assert len(reply) == 1 and msg.get("header.url_matched") in reply[0] and "Sugar" in reply[0]


def test_exact_product_name_shows_the_product(world):
    reply = world.say("Sugar")
    assert len(reply) == 1 and msg.get("header.found_yes") in reply[0] and "Sugar" in reply[0] and "100" in reply[0]
    assert world.ai_calls == []


def test_digits_only_messages(world):
    assert world.say("12") == [msg.get("order.digits_short")]
    assert world.say("12345678901") == [msg.get("order.digits_not_found")]       # an 11-digit number that is no order
    assert world.ai_calls == []


# ── the cart and "Place Order" ────────────────────────────────────────────────────────────────

def test_cart_lines_add_change_and_remove(world):
    reply = world.say("Sugar (2)")
    assert len(reply) == 1 and "Sugar" in reply[0] and "× 2" in reply[0] and world.cart() == [("Sugar", 2)]
    assert "× 5" in world.say("Sugar (5)")[0] and world.cart() == [("Sugar", 5)]
    assert world.say("Sugar (0)") == [msg.get("cart.item_removed")] and world.cart() == []
    assert world.say("Sugar (0)") == [msg.get("cart.not_in_cart")]
    assert world.say("Nothing (1)") == [msg.get("cart.not_found_hint", name="Nothing", hint="")]
    assert world.ai_calls == []


def test_product_code_commands_use_the_cart_line_path(world):
    world.say("Sugar")                                         # a list was shown: bare codes count now
    reply = world.say("101 3")
    assert len(reply) == 1 and "Sugar" in reply[0] and world.cart() == [("Sugar", 3)]
    assert "Sugar" in world.say("101 0")[0] and world.cart() == []
    assert world.ai_calls == []


def test_place_order_with_an_empty_cart(world):
    reply = world.say("Place Order")
    assert len(reply) == 1 and "Sugar" not in reply[0] and world.ai_calls == []


# ── everything else goes to the AI ───────────────────────────────────────────────────────────

def test_free_text_goes_to_the_ai(world):
    assert world.say("tell me something") == [] and world.ai_calls == ["tell me something"]
    world.ai = lambda t: Outcome(replied=False)                 # the AI could not be used
    assert world.say("tell me more") == [msg.get("error.generic")]
    world.ai = lambda t: Outcome(replied=False, rewrite_text="Place Order")   # the AI turned it into an order wish
    reply = world.say("order korbo")
    assert len(reply) == 1 and reply != [msg.get("error.generic")] and world.ai_calls[-1] == "order korbo"


# ── the page owner is writing to the customer ────────────────────────────────────────────────

def test_the_bot_is_silent_while_the_owner_holds_or_pauses_and_answers_again_after_resume(world):
    from app.integrations import live_inbox as inbox
    mp = world.page.meta_page_id
    inbox.add_message(mp, "cust-1", "customer", "hello")
    try:
        inbox.hold(mp, "cust-1")
        assert world.say("hello") == [] and world.ai_calls == []
        inbox.resume(mp, "cust-1")
        inbox.pause(mp, "cust-1", 30)
        assert world.say("Sugar (2)") == [] and world.cart() == []          # not even cart lines
        inbox.resume(mp, "cust-1")
        world.say("hello")
        assert world.ai_calls == ["hello"]                                  # the bot answers again
    finally:
        inbox.delete_customer(mp, "cust-1")


def test_an_owner_message_typed_in_messenger_holds_the_bot(world):
    from app.integrations import live_inbox as inbox
    from app.modules.bot.services import inbox_recorder
    mp = world.page.meta_page_id
    inbox.add_message(mp, "cust-1", "customer", "hello")
    try:
        inbox_recorder.record_echo(mp, {"recipient": {"id": "cust-1"}, "message": {"mid": "e1", "text": "I'll handle this", "is_echo": True}})
        assert world.say("is it available?") == [] and world.ai_calls == []
    finally:
        inbox.delete_customer(mp, "cust-1")


# ── product codes with the P prefix ──────────────────────────────────────────────────────────

def test_p_code_adds_the_product_without_a_list_shown_first(world):
    reply = world.say("P101")                                   # no search before it: a P code is always a code
    assert len(reply) == 1 and "Sugar" in reply[0] and world.cart() == [("Sugar", 1)]
    assert world.ai_calls == []


def test_p_code_with_a_quantity_means_that_many(world):
    reply = world.say("P101 5")
    assert len(reply) == 1 and world.cart() == [("Sugar", 5)]
    world.say("p101 4")                                          # lower case works, and a new quantity replaces the old
    assert world.cart() == [("Sugar", 4)]
    assert "Sugar" in world.say("P-101 0")[0] and world.cart() == []
    assert world.ai_calls == []


def test_a_bare_number_still_needs_a_list_but_a_p_code_does_not(world):
    world.say("101")                                             # no list shown: a bare number is not a code
    assert world.cart() == [] and world.ai_calls == []           # (the digits-only guard answers it; the AI is not called)
    world.say("P101 2")
    assert world.cart() == [("Sugar", 2)]


def test_an_unknown_p_code_is_not_a_command(world):
    world.say("P999")
    assert world.ai_calls == ["P999"] and world.cart() == []


# ── the order form is its own message ────────────────────────────────────────────────────────

def _payment_profile(world):
    bp = models.BusinessProfile(page_id=world.page.id, business_address="Dhaka", contact_phone="01700000000",
                                delivery_charge_default=60, max_delivery_days=3, cod_enabled=False,
                                accepted_payment_methods=[{"method": "bkash", "number": "01711111111"}])
    world.db.add(bp)
    world.db.commit()
    return bp


def test_place_order_sends_the_order_data_and_the_form_as_two_messages(world):
    _payment_profile(world)
    try:
        world.say("P101 2")
        out = world.say("Place Order")
        assert len(out) == 2
        data, form = out
        assert "Sugar" in data and "bkash" in data.lower() and msg.get("form.copy_header") in data
        assert msg.get("form.label.transaction_id") not in data          # nothing of the form inside the first message
        assert msg.get("form.label.transaction_id") in form and msg.get("form.label.contact_phone") in form
        assert "Sugar" not in form and "bkash" not in form.lower() and msg.get("form.copy_header") not in form
    finally:
        world.db.query(models.BusinessProfile).filter_by(page_id=world.page.id).delete()
        world.db.commit()


def _filled_form(phone="01712345678"):
    return "\n".join([
        f"{msg.get('form.label.name')}: Rahim", f"{msg.get('form.label.contact_phone')}: {phone}",
        f"{msg.get('form.label.payment_phone')}: 01711111111", f"{msg.get('form.label.payment_method')}: bkash",
        f"{msg.get('form.label.transaction_id')}: TXN12345678", f"{msg.get('form.label.district')}: Dhaka",
        f"{msg.get('form.label.upazila')}: Savar", f"{msg.get('form.label.street_address')}: Road 1"])


def test_a_form_error_is_a_short_text_followed_by_the_bare_form(world):
    _payment_profile(world)
    try:
        world.say("P101 2")
        out = world.say(_filled_form(phone="123"))                        # the contact phone is wrong
        assert len(out) == 2
        error, form = out
        assert "Contact Phone" in error and msg.get("form.label.transaction_id") not in error
        assert msg.get("form.label.transaction_id") in form and "Contact Phone" in form
        assert not form.lstrip().startswith(error[:20])
    finally:
        world.db.query(models.BusinessProfile).filter_by(page_id=world.page.id).delete()
        world.db.commit()
