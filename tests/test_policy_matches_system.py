"""The built-in Privacy Policy and Terms must match what the system really does, in plain words.
Internal details (hours, storage, providers' names, flows) must not be published. If one of these fails,
change the text in legal_defaults.py and the frontend Data Deletion page together with the code."""
from app import models
from app.modules.site.services import legal_defaults as legal

COMPANY = {"name": "Acme", "product_name": "Nuronixis", "email": "a@b.co"}
BOTH = [(legal.privacy_policy, "privacy"), (legal.terms_of_service, "terms")]


def _text(fn, lang="en"):
    return fn(COMPANY, lang)


def test_both_languages_are_published():
    for fn, _ in BOTH:
        assert "As per company policy" in _text(fn, "en")
        assert "কোম্পানির নীতি অনুযায়ী" in _text(fn, "bn")


def test_deletion_is_24_hours_and_has_no_approval_step():
    for fn, _ in BOTH:
        en = _text(fn, "en")
        assert "within 24 hours" in en
        assert "approv" not in en.lower()
        assert "2 business days" not in en and "30 days" not in en


def test_company_can_delete_or_change_any_data_at_any_time():
    assert "can delete, handle or change any data at any time" in _text(legal.privacy_policy)


def test_messages_are_seen_but_not_changed():
    p = _text(legal.privacy_policy)
    assert "we can see the messages that come into the system" in p
    assert "We do not change the messages we receive" in p


def test_no_internal_details_are_published():
    import re
    banned = [r"hours?(?! ?\w*deletion)", r"memory", r"database", r"cleanup", r"cron", r"redis", r"queue",
              r"cloudflare", r"google sheet", r"export", r"retention", r"ttl", r"logs?", r"sheet"]
    for fn, _ in BOTH:
        text = _text(fn, "en").lower().replace("within 24 hours", "")
        for pattern in banned:
            assert not re.search(pattern, text), f"{fn.__name__} exposes {pattern!r}"


def test_no_model_or_provider_is_named():
    for fn, _ in BOTH:
        for lang in ("en", "bn"):
            text = _text(fn, lang)
            for name in ("OpenAI", "Anthropic", "Claude", "Gemini", "Azure"):
                assert name not in text


def test_no_message_text_column_in_database():
    assert not hasattr(models.ConversationSession, "recent_turns")


def test_terms_state_legal_action_for_misuse_in_both_languages():
    en = _text(legal.terms_of_service, "en")
    assert "If anyone breaks the rules, harms this application or misuses it" in en
    assert "take proper legal action against them according to the law of Bangladesh" in en
    assert "বাংলাদেশের আইন অনুযায়ী" in _text(legal.terms_of_service, "bn")
