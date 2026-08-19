"""Tests for the privacy notice — F2 requirement 4.

Each acceptance criterion is one test, and they are written as content
assertions rather than structural ones. A notice that renders beautifully and
omits the sentence about detection missing PII satisfies no requirement at all.

The retention test is the one that earns its place long-term: it derives 720
from the configured retention window rather than asserting the literal, so
changing `QUESTION_LOG_RETENTION_DAYS` without updating the notice fails here
instead of shipping a promise the code no longer keeps.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from api.main import app
from guardrails import config
from guardrails.config import _privacy_notice


@pytest.fixture
def client():
    return TestClient(app)


def _text(notice) -> str:
    return " ".join(
        f"{s['heading']} {s['body']}" for s in notice["sections"]
    ).lower()


# --- the five statements the requirement demands ------------------------------

def test_it_says_detection_can_miss_pii_and_misclassify(client):
    """4.1."""
    body = _text(client.get("/api/privacy-notice").json())
    assert "can miss" in body
    assert "mistake" in body or "misclassif" in body


@pytest.mark.parametrize("kind", [
    "names", "case numbers", "addresses", "phone numbers", "email addresses",
    "dates of birth", "social security numbers", "docket numbers",
])
def test_it_names_every_type_the_user_should_not_enter(client, kind):
    """4.2 — all eight, enumerated so a dropped one fails loudly."""
    assert kind in _text(client.get("/api/privacy-notice").json())


def test_it_states_the_retention_window_in_hours(client):
    """4.3. Derived from config, not asserted as a literal: change the window
    without changing the notice and this goes red."""
    notice = client.get("/api/privacy-notice").json()
    expected = config.QUESTION_LOG_RETENTION_DAYS * 24
    assert notice["retention_hours"] == expected
    assert str(expected) in _text(notice)
    assert expected <= 720, "requirement 4.3 caps retention at 720 hours"


def test_it_says_raw_text_pii_and_linkable_identifiers_are_not_stored(client):
    """4.4."""
    body = _text(client.get("/api/privacy-notice").json())
    assert "original text" in body
    assert "not stored" in body
    assert "links a question back to you" in body


def test_it_says_domestic_violence_text_is_replaced_by_the_marker(client):
    """4.5."""
    body = _text(client.get("/api/privacy-notice").json())
    assert "domestic violence" in body
    assert config.SENSITIVE_TEXT_WITHHELD.lower() in body


# --- how it is served ---------------------------------------------------------

def test_the_notice_is_public(client):
    """It is for the person typing the question. Putting it behind the
    dashboard token would defeat the point of having one."""
    assert client.get("/privacy-notice").status_code == 200
    assert client.get("/api/privacy-notice").status_code == 200


def test_spanish_is_served_when_asked_for():
    notice = _privacy_notice("es")
    assert notice["locale"] == "es"
    body = _text(notice)
    assert "violencia doméstica" in body
    assert "nombres" in body


def test_the_spanish_notice_makes_the_same_five_statements():
    """A translation that quietly drops a clause is a notice in one language
    and decoration in the other."""
    body = _text(_privacy_notice("es"))
    assert "pasar por alto" in body                      # 4.1, can miss
    assert "números de caso" in body                     # 4.2
    assert str(config.QUESTION_LOG_RETENTION_DAYS * 24) in body   # 4.3
    assert "no se guarda" in body                        # 4.4
    assert "violencia doméstica" in body                 # 4.5


def test_an_unknown_language_falls_back_to_english(client):
    assert client.get("/api/privacy-notice", params={"lang": "fr"}).json()["locale"] == "en"


def test_both_locales_carry_the_same_number_of_sections():
    assert len(_privacy_notice("en")["sections"]) == len(_privacy_notice("es")["sections"])


def test_the_notice_never_carries_a_placeholder_it_does_not_configure():
    """The marker quoted in the domestic-violence section has to be the one the
    gap log actually writes, or the notice describes a different system."""
    assert config.SENSITIVE_TEXT_WITHHELD in " ".join(
        s["body"] for s in _privacy_notice("en")["sections"]
    )
