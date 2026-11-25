"""The bot answers products, orders, what the shop is and delivery / payment / discount; other shop questions get
the Page link (fixed texts, no AI-written answer)."""
import json

from app import models
from app.modules.bot.services.ai import decision as d


def _parse(obj):
    return d.parse(json.dumps(obj), set(), [])


def test_parser_knows_the_new_choices():
    assert _parse({"action": "visit_page"}).action == "visit_page"
    assert _parse({"action": "shop_about"}).action == "shop_about"
    assert _parse({"action": "shop_info", "kind": "delivery"}).kind == "delivery"
    assert _parse({"action": "shop_info", "kind": "address"}).kind is None        # not a topic: delivery + payment
    assert d.parse_light(json.dumps({"kind": "shop_question", "label": "browsing"}))["kind"] == "shop_question"


def test_prompt_sends_other_shop_questions_to_the_page():
    prompt = d.build_system_prompt(["grocery"])
    assert {"visit_page", "shop_about", "shop_info"} <= d.ACTIONS
    assert "- visit_page:" in prompt and "address" in prompt and "Never answer these questions yourself" in prompt
    assert '"action":"shop_info","say"' not in prompt          # shop_info no longer writes its own sentence
    assert "shop_question" in d.build_light_prompt()


class _BP:
    def __init__(self, **kw):
        self.__dict__.update(dict(delivery_charge_default=60, delivery_area_overrides=[{"area": "Outside Dhaka", "charge": 120}],
                                  max_delivery_days=3, cod_enabled=True,
                                  accepted_payment_methods=[{"method": "bkash", "number": "01700000000"}, {"method": "nagad"}],
                                  main_products=None, business_types=[]), **kw)


class _Page:
    def __init__(self, bp=None, **kw):
        self.business_profile = bp
        self.page_url = kw.get("page_url")
        self.meta_page_id = kw.get("meta_page_id", "1234567890")
        self.page_name = kw.get("page_name", "Grocery Bazar")
        self.id = kw.get("id")


def test_visit_page_sends_the_page_link():
    from app.modules.bot.services.messenger import shop_answers
    assert "https://facebook.com/1234567890" in shop_answers.visit_page(_Page())
    assert "https://facebook.com/grocerybazar" in shop_answers.visit_page(_Page(page_url="https://facebook.com/grocerybazar"))
    no_link = shop_answers.visit_page(_Page(meta_page_id=None))
    assert "http" not in no_link and "পেজ" in no_link


def test_delivery_and_payment_are_fixed_facts(monkeypatch):
    from app.modules.bot.services.messenger import shop_answers
    page = _Page(_BP())
    delivery = shop_answers.order_facts(None, page, "delivery")
    assert "৳60" in delivery and "Outside Dhaka: ৳120" in delivery and "3 দিনের" in delivery and "💳" not in delivery
    payment = shop_answers.order_facts(None, page, "payment")
    assert "Bkash, Nagad" in payment and "আছে" in payment and "0170" not in payment    # numbers come with the order form
    both = shop_answers.order_facts(None, page, None)
    assert "🚚" in both and "💳" in both
    assert "অর্ডারের সারাংশে" in shop_answers.order_facts(None, _Page(_BP(delivery_charge_default=None)), "delivery")
    monkeypatch.setattr(shop_answers.product_service, "discount_summary", lambda db, pid: (10, 3))
    assert "3টি পণ্যে ছাড়" in shop_answers.order_facts(None, page, "discount")
    monkeypatch.setattr(shop_answers.product_service, "discount_summary", lambda db, pid: (10, 0))
    assert "কোনো পণ্যে ছাড় নেই" in shop_answers.order_facts(None, page, "discount")


def test_about_names_the_shop_and_what_it_sells(monkeypatch):
    from app.modules.bot.services.messenger import shop_answers
    monkeypatch.setattr(shop_answers, "_get_catalog_summary", lambda db, pid: "আমরা বিক্রি করি: চাল, তেল")
    text = shop_answers.about(None, _Page(page_name="Grocery Bazar"))
    assert text.startswith("আমরা Grocery Bazar") and "চাল, তেল" in text


def test_no_ai_written_shop_answer_is_left():
    import app.modules.bot.services.messenger.gates as gates
    from app.modules.bot.messages import msg
    assert not hasattr(gates, "_answer_business_info_query")
    assert "business_info_llm" not in msg._data


def test_shop_texts_carry_no_hint_of_their_own(monkeypatch):
    """The usual next-step line follows every answer, so the shop texts must not repeat it."""
    from app.modules.bot.services.messenger import shop_answers
    page = _Page(_BP())
    for text in (shop_answers.visit_page(page), shop_answers.order_facts(None, page, None)):
        assert "পণ্য খুঁজতে" not in text


def test_what_do_you_sell_starts_with_the_shop_name(monkeypatch):
    from app.modules.bot.services.messenger import shop_answers
    monkeypatch.setattr(shop_answers, "_get_catalog_summary", lambda db, pid: "আমরা বিক্রি করি: চাল")
    assert shop_answers.about(None, _Page(page_name="Grocery Bazar")).startswith("আমরা Grocery Bazar 😊 আমরা বিক্রি করি")
    assert shop_answers.about(None, _Page(page_name="")).startswith("আমরা একটি অনলাইন শপ")
