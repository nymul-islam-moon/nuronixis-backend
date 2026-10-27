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


def test_policy_states_order_hours():
    assert f"{legal._ORDER_RETENTION_HOURS} hours after the order is placed" in _policy()


def test_terms_state_same_hours():
    terms = legal.terms_of_service(COMPANY, chat_memory.TTL_HOURS)
    assert f"after {chat_memory.TTL_HOURS} hours and order records after {legal._ORDER_RETENTION_HOURS} hours" in terms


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


def test_policy_states_saved_customers_are_optional_and_not_permanent():
    p = _policy()
    assert "chosen to store customers" in p and "not kept permanently" in p


def test_policy_and_terms_state_self_service_delete():
    assert "Privacy &amp; data" in _policy()
    assert "delete your account and all of its data yourself" in legal.terms_of_service(COMPANY, chat_memory.TTL_HOURS)


def test_business_named_like_the_product_is_described_as_operator():
    same = {"name": "Nuronixis", "product_name": "Nuronixis", "email": "a@b.co"}
    p = legal.privacy_policy(same, chat_memory.TTL_HOURS)
    assert "operated by <strong>Nuronixis</strong>" in p and "product of" not in p
    other = {"name": "Acme", "product_name": "Nuronixis", "email": "a@b.co"}
    assert "a product of <strong>Acme</strong>" in legal.terms_of_service(other, chat_memory.TTL_HOURS)


def test_default_company_is_the_licensed_business():
    from app.modules.site.services import company_service as c
    assert c.DEFAULTS["name"] == "Nuronixis" and "Pallabi" in c.DEFAULTS["address"] and "1216" in c.DEFAULTS["address"]


def test_policy_names_the_proprietor_when_set():
    from app.modules.site.services import company_service as c
    company = {"name": "Nuronixis", "product_name": "Nuronixis", "owner": c.DEFAULTS["owner"], "email": "a@b.co"}
    assert c.DEFAULTS["owner"] == "Nymul Islam Moon"
    for html in (legal.privacy_policy(company, 24), legal.terms_of_service(company, 24)):
        assert "proprietor: Nymul Islam Moon" in html and "Proprietor: Nymul Islam Moon" in html


def test_protected_page_cannot_delete_itself():
    import pytest
    from types import SimpleNamespace
    from fastapi import HTTPException
    from app.modules.pages.services import page_service
    page = SimpleNamespace(is_protected=True, page_password_hash="x", page_name="Demo", page_username="demo", id="1")
    with pytest.raises(HTTPException) as e:
        page_service.delete_own_account(None, page, "x", "Demo")
    assert e.value.status_code == 403
