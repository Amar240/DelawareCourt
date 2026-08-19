"""Tests for F2 steps 5-6 — personal-name and address detection.

Two claims pull against each other here, and both have to hold:

1. Names that a user plainly supplied get removed before anything downstream
   sees them.
2. Court names, buildings, counties and months are NEVER removed.

The second is not politeness, it is correctness. The redacted string is what
gets embedded, so redacting "Court of Common Pleas" does not over-protect the
user — it deletes their search term and hands them an abstention on a question
the corpus answers. Every false-positive test in this file is really a
retrieval-quality test wearing a privacy hat.

The Comprehend tests use a stub client. Calling the real service from a test
would make the suite need credentials, a network, and a budget, and would test
Amazon's model rather than this code's handling of it.
"""

from __future__ import annotations

import pytest

from guardrails import names, redact
from guardrails.config import REDACTION_PLACEHOLDERS


# --- the placeholders the spec actually names --------------------------------

def test_placeholders_match_the_specification():
    """Requirement 2 names these strings character for character. `[NAME]` and
    `[DOCKET]` — what this started with — are not what it says."""
    assert REDACTION_PLACEHOLDERS["NAME"] == "[PERSON_NAME]"
    assert REDACTION_PLACEHOLDERS["DOCKET"] == "[DOCKET_NUMBER]"


# --- names that should be caught ---------------------------------------------

@pytest.mark.parametrize("query,removed", [
    ("my name is John Smith and I need to file", "John Smith"),
    ("I am Sarah Lopez and I need help", "Sarah Lopez"),
    ("this is Robert Allen Johnson calling", "Robert Allen Johnson"),
    ("what does Judge Williams need from me", "Williams"),
    ("I spoke to Officer Daniels", "Daniels"),
    ("my landlord Michael Brown kept my deposit", "Michael Brown"),
    ("my ex-husband David keeps calling", "David"),
    ("I want to file against Robert Johnson", "Robert Johnson"),
    ("a man named Peter Wallace served me", "Peter Wallace"),
])
def test_a_cued_name_is_replaced(query, removed):
    result = redact.redact(query)
    assert result.ok
    assert removed not in result.text
    assert "[PERSON_NAME]" in result.text


def test_the_cue_survives_so_the_sentence_still_routes():
    """"my name is [PERSON_NAME]" keeps the shape the privacy guards read.
    Swallowing the cue as well would leave a bare placeholder and lose it."""
    result = redact.redact("my name is John Smith")
    assert result.text == "my name is [PERSON_NAME]"


def test_a_name_and_a_phone_number_are_both_removed():
    result = redact.redact("I am Sarah Lopez, call me at 302-555-1234")
    assert result.ok
    assert "Sarah" not in result.text and "302-555-1234" not in result.text
    assert "[PERSON_NAME]" in result.text and "[PHONE]" in result.text


def test_text_outside_the_name_is_preserved_exactly():
    """Requirement 2.10."""
    result = redact.redact("my landlord Michael Brown will not return my deposit")
    assert result.text == "my landlord [PERSON_NAME] will not return my deposit"


# --- names that must NOT be caught -------------------------------------------

@pytest.mark.parametrize("query", [
    "how do I appeal to the Court of Common Pleas",
    "how do I file in Justice of the Peace Court in New Castle County",
    "what is the Protection From Abuse process in Family Court",
    "who is the Prothonotary in Kent County",
    "how much does it cost to file in Superior Court in March",
    "can I bring my dog to the Leonard L. Williams Justice Center",
    "how do I file a case against Delaware Department of Labor",
    "what are the Family Court hours on Monday",
    "where is the Register in Chancery",
    "how do I contact the Administrative Office of the Courts",
])
def test_court_and_place_names_are_never_redacted(query):
    """Each of these would become a retrieval failure, not merely an
    over-redaction: the placeholder is what gets embedded."""
    result = redact.redact(query)
    assert result.ok
    assert result.text == query, f"redacted a court/place name in: {query}"


def test_a_protected_phrase_beats_an_overlapping_name_capture():
    """The bug this test was written for: the title pattern fires on "Justice",
    captures "Center", and "Center" alone looks like a perfectly ordinary
    surname. Checking the capture against the whole query shows it sitting
    inside a building name."""
    spans = names.detect_regex("meet me at the Leonard L. Williams Justice Center")
    assert spans == []


def test_a_month_after_a_cue_is_not_a_person():
    assert names.detect_regex("my hearing is against April deadlines") == []


# --- the shape of the detector -----------------------------------------------

def test_there_is_no_bare_capitalised_token_rule():
    """The design constraint, asserted rather than trusted. Capitalised words
    with no cue in front of them are left alone — that is the whole reason this
    module can run on a corpus full of proper nouns."""
    query = "Smith Johnson Williams Brown Delaware Chancery"
    assert names.detect_regex(query) == []


def test_regex_detection_never_raises_on_odd_input():
    for value in ("", "   ", "!!!", "a" * 5000, "MY NAME IS SHOUTING"):
        names.detect_regex(value)


def test_a_capture_is_bounded_to_three_tokens():
    """The pattern caps the span, not just the guard after it. Twenty
    capitalised words after "my name is" redact the first three and leave the
    rest — an unbounded capture would swallow the rest of the sentence."""
    query = "my name is " + " ".join(["Xavier"] * 20)
    spans = names.detect_regex(query)
    assert len(spans) == 1
    start, end, _ = spans[0]
    assert query[start:end] == "Xavier Xavier Xavier"


def test_an_over_long_single_token_is_rejected():
    """The character guard is a backstop for a token no person is named."""
    assert names.detect_regex("my name is " + "A" + "a" * 70) == []


# --- Comprehend --------------------------------------------------------------

class StubComprehend:
    """Stands in for `boto3.client("comprehend")`."""

    def __init__(self, entities=None, raises=None):
        self.entities = entities or []
        self.raises = raises
        self.calls = []

    def detect_pii_entities(self, Text, LanguageCode):  # noqa: N803 - boto3 casing
        self.calls.append(Text)
        if self.raises:
            raise self.raises
        return {"Entities": self.entities}


def test_comprehend_names_are_taken_when_confident():
    text = "the person who served me was sarah lopez"
    stub = StubComprehend([
        {"Type": "NAME", "Score": 0.99, "BeginOffset": 28, "EndOffset": 39},
    ])
    assert names.detect_comprehend(text, client=stub) == [(28, 39, "NAME")]


def test_a_low_confidence_entity_is_ignored():
    """A false positive deletes a word from the query before it is embedded, so
    the bar is set high."""
    stub = StubComprehend([
        {"Type": "NAME", "Score": 0.4, "BeginOffset": 0, "EndOffset": 5},
    ])
    assert names.detect_comprehend("hello there", client=stub) == []


def test_comprehend_types_this_project_does_not_use_are_ignored():
    """Phone, email and SSN have deterministic patterns already. Taking
    Comprehend's version instead would make the same query redact differently
    depending on whether the network was up."""
    stub = StubComprehend([
        {"Type": "PHONE", "Score": 0.99, "BeginOffset": 0, "EndOffset": 5},
        {"Type": "DATE_TIME", "Score": 0.99, "BeginOffset": 6, "EndOffset": 10},
    ])
    assert names.detect_comprehend("12345 june", client=stub) == []


def test_comprehend_does_not_get_to_redact_a_court_name():
    """A general NER model has no idea "Chancery" is a court here, and labels
    court names as people often enough to matter."""
    text = "how do I file in the Court of Chancery"
    stub = StubComprehend([
        {"Type": "NAME", "Score": 0.99, "BeginOffset": 21, "EndOffset": 38},
    ])
    assert names.detect_comprehend(text, client=stub) == []


def test_a_comprehend_failure_raises_rather_than_returning_nothing():
    """An empty list is indistinguishable from "there were no names". Treating a
    failed call as a clean result is how a fail-closed boundary quietly stops
    being one."""
    stub = StubComprehend(raises=RuntimeError("throttled"))
    with pytest.raises(names.NameDetectionError):
        names.detect_comprehend("my name is John Smith", client=stub)


def test_comprehend_mode_still_runs_the_cue_patterns():
    stub = StubComprehend([])
    spans = names.detect("my name is John Smith", mode="comprehend", client=stub)
    assert spans, "the regex layer should run underneath Comprehend"
    assert stub.calls, "Comprehend should also have been asked"


def test_regex_mode_never_calls_comprehend():
    stub = StubComprehend([])
    names.detect("my name is John Smith", mode="regex", client=stub)
    assert stub.calls == []


def test_an_unknown_mode_degrades_to_regex_with_a_warning(caplog):
    import logging

    with caplog.at_level(logging.WARNING, logger="guardrails.names"):
        spans = names.detect("my name is John Smith", mode="magic")
    assert spans
    assert "unknown NAME_DETECTION mode" in caplog.text


def test_a_comprehend_failure_fails_the_whole_redaction_closed(monkeypatch):
    """Requirement 1.4, end to end. A silent downgrade from real NER to eight
    regexes is a privacy regression no operator would ever see."""
    def boom(raw, mode=None, client=None):
        raise names.NameDetectionError("ThrottlingException: rate exceeded")

    monkeypatch.setattr(redact.names, "detect", boom)
    result = redact.redact("my name is John Smith")
    assert result.ok is False
    assert result.text == ""
    assert "name detector failure" in (result.error or "")


# --- the SSN warning (requirement 4.7) ---------------------------------------

def test_an_ssn_earns_an_explicit_warning():
    from guardrails.config import SSN_WARNING_TEXT
    from guardrails.pipeline import guarded_answer
    from guardrails.ratelimit import RateLimiter

    def answer_fn(q, top_k=5, **kw):
        return {"mode": "retrieval", "text": "some text", "confidence": 0.9,
                "citations": [{"url": "https://courts.delaware.gov/x.aspx",
                               "title": "X", "court": "jp"}]}

    resp = guarded_answer("my ssn is 123-45-6789, how do I file a claim",
                          client_id="t",
                          rate_limiter=RateLimiter(max_requests=99, window_seconds=60),
                          answer_fn=answer_fn)
    assert SSN_WARNING_TEXT in resp.warnings


def test_no_ssn_means_no_warning():
    from guardrails.config import SSN_WARNING_TEXT
    from guardrails.pipeline import guarded_answer
    from guardrails.ratelimit import RateLimiter

    def answer_fn(q, top_k=5, **kw):
        return {"mode": "abstain", "text": "", "confidence": 0.1, "citations": []}

    resp = guarded_answer("how do I file a claim", client_id="t",
                          rate_limiter=RateLimiter(max_requests=99, window_seconds=60),
                          answer_fn=answer_fn)
    assert SSN_WARNING_TEXT not in resp.warnings
