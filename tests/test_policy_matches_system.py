"""The built-in Privacy Policy and Terms must state what the system really does.
If one of these fails, change the policy text (legal_defaults.py) and the
frontend Data Deletion page together with the code."""
import fakeredis
import pytest

from app import models
from app.integrations import chat_memory
from app.modules.ops.services import log_maintenance
from app.modules.site.services import legal_defaults as legal

COMPANY = {"name": "Acme", "product_name": "Nuronixis", "email": "a@b.co"}


@pytest.fixture(autouse=True)
def redis_stub(monkeypatch):
    monkeypatch.setattr(chat_memory, "_client", fakeredis.FakeRedis(decode_responses=True))


def _policy():
    return legal.privacy_policy(COMPANY, chat_memory.TTL_HOURS)


def test_policy_states_message_memory_hours():
    assert f"{chat_memory.TTL_HOURS} hours after the last message" in _policy()
    assert "memory only" in _policy()


def test_no_message_text_column_in_database():
    assert not hasattr(models.ConversationSession, "recent_turns")


def test_policy_states_server_log_hours():
    assert f"kept for {log_maintenance.SYSTEM_WINDOW_HOURS} hours" in _policy()


def test_policy_states_orders_leave_for_the_owners_google_sheet():
    from app.models import customers as order_models
    assert not hasattr(order_models.OrderGroup, "cleanup_at")          # no fixed 24 h order TTL any more
    p = _policy()
    assert "daily order export" in p and "own Google Sheet" in p and "deleted after a few days" in p
    assert "Google (Google Sheets)" in p                                # listed as a processor


def test_terms_state_message_hours_and_the_order_export():
    terms = legal.terms_of_service(COMPANY, chat_memory.TTL_HOURS)
    assert f"deleted automatically after {chat_memory.TTL_HOURS} hours" in terms
    assert "Orders leave Nuronixis at the daily order export" in terms


def test_turns_expire_and_are_capped():
    chat_memory.append_turns("p1", "u1", [("user", "x" * 900), ("bot", "y" * 900)])
    t = chat_memory.get_turns("p1", "u1")
    assert len(t[0]["text"]) == 400 and len(t[1]["text"]) == 200
    for _ in range(10):
        chat_memory.append_turns("p1", "u1", [("user", "hi")])
    assert len(chat_memory.get_turns("p1", "u1")) == chat_memory.MAX_TURNS
    assert chat_memory._redis().ttl("chat:v1:p1:u1") == chat_memory.TTL_HOURS * 3600


def test_clear_and_page_purge():
    chat_memory.append_turns("p1", "u1", [("user", "a")])
    chat_memory.append_turns("p1", "u2", [("user", "b")])
    chat_memory.append_turns("p2", "u1", [("user", "c")])
    chat_memory.clear("p1", "u1")
    assert chat_memory.get_turns("p1", "u1") == []
    assert chat_memory.purge_page("p1") == 1
    assert chat_memory.get_turns("p2", "u1") != []


def test_policy_states_customer_details_are_never_reused():
    from app import models as m
    assert not hasattr(m, "CustomerCheckoutInfo")                       # nothing pre-fills a later order
    p = _policy()
    assert "never kept to fill in a later order" in p and "Customers spreadsheet" in p


def test_policy_and_terms_state_self_service_delete():
    assert "Privacy &amp; data" in _policy()
    assert "ask to delete your account and all of its data" in legal.terms_of_service(COMPANY, chat_memory.TTL_HOURS)


def test_business_named_like_the_product_is_described_as_operator():
    same = {"name": "Nuronixis", "product_name": "Nuronixis", "email": "a@b.co"}
    p = legal.privacy_policy(same, chat_memory.TTL_HOURS)
    assert "operated by <strong>Nuronixis</strong>" in p and "product of" not in p
    other = {"name": "Acme", "product_name": "Nuronixis", "email": "a@b.co"}
    assert "a product of <strong>Acme</strong>" in legal.terms_of_service(other, chat_memory.TTL_HOURS)


def test_default_company_is_the_licensed_business():
    from app.modules.site.services import company_service as c
    assert c.DEFAULTS["name"] == "Nuronixis" and "Pallabi" in c.DEFAULTS["address"] and "1216" in c.DEFAULTS["address"]


def test_no_personal_name_option_on_the_site():
    from app.modules.site.services import company_service as c
    assert "owner" not in c.FIELDS and "owner" not in c.DEFAULTS
    company = {"name": "Nuronixis", "product_name": "Nuronixis", "email": "a@b.co", "owner": "Somebody"}
    for html in (legal.privacy_policy(company, 24), legal.terms_of_service(company, 24)):
        assert "Somebody" not in html and "roprietor" not in html


def test_delete_flow_needs_approval_and_policy_says_so():
    from app.modules.pages.services import deletion_request_service as d
    p = _policy()
    assert "usually within 2 business days and always within 30 days" in p
    assert d.APPROVAL_DAYS == 7


def test_policy_mentions_sales_team_access():
    p = _policy()
    assert "sales team" in p and "cannot see customers, messages or orders" in p
