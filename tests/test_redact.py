"""Tests for the F2 PII redaction layer.

Two things are being proved here, and they are different claims:

1. `redact()` rewrites what it should and leaves alone what it should not.
2. `guarded_answer()` passes the REDACTED string downstream — the structural
   guarantee. The strongest test in this file is the `answer_fn` spy asserting it
   was never called, because that proves PII cannot arrive rather than that it
   usually doesn't.

`tests/test_guardrails.py` should need no changes for any of this to pass. If it
breaks, the wiring changed behaviour rather than adding a layer.
"""

from __future__ import annotations

import json
import os

import pytest

from guardrails import redact
from guardrails.config import REDACTION_PLACEHOLDERS
from guardrails.pipeline import guarded_answer
from guardrails.ratelimit import RateLimiter


# --- the normal path ---------------------------------------------------------

def test_query_with_no_pii_is_returned_untouched():
    """The overwhelmingly common case. Redaction must cost nothing here."""
    q = "how do I file for divorce in Family Court"
    r = redact.redact(q)
    assert r.ok
    assert r.text == q
    assert r.entities == ()
    assert redact.kinds(r) == frozenset()


def test_empty_query_is_not_a_redaction_failure():
    """An empty query is sanitize's problem. Redaction passes it through so the
    existing empty_query block is what reports it."""
    r = redact.redact("   ")
    assert r.ok
    assert r.entities == ()


# --- detection ---------------------------------------------------------------

@pytest.mark.parametrize(
    "query,kind",
    [
        ("call me at 302-555-1234", "PHONE"),
        ("email me at amar@udel.edu", "EMAIL"),
        ("my ssn is 123-45-6789", "SSN"),
        ("status of case CR24-1234", "CASE_NUMBER"),
        ("status of case number 2024-1234", "CASE_NUMBER"),
        ("look up docket number 55-9182", "DOCKET"),
    ],
)
def test_pii_is_replaced_with_its_typed_placeholder(query, kind):
    r = redact.redact(query)
    assert r.ok
    assert REDACTION_PLACEHOLDERS[kind] in r.text
    assert kind in redact.kinds(r)


def test_both_case_number_forms_produce_the_same_placeholder():
    """The merge F2 exists for.

    Before this, the coded form was a `sanitize` warning that `privacy_guard`
    never saw, and the worded form was a `privacy_guard` pattern that `sanitize`
    never saw. Each module missed what the other caught.
    """
    coded = redact.redact("status of case CR24-1234")
    worded = redact.redact("status of case number 2024-1234")
    assert redact.kinds(coded) == redact.kinds(worded) == frozenset({"CASE_NUMBER"})


def test_placeholders_are_typed_not_deleted():
    """The shape of the question is what routes it.

    "who posted bail for [NAME]" must still read as an investigative request.
    Deleting the span instead of labelling it would destroy that signal — which
    is the entire reason placeholders are typed.
    """
    r = redact.redact("reach me on 302-555-1234")
    assert "[PHONE]" in r.text
    assert "302-555-1234" not in r.text
    assert r.text.startswith("reach me on ")


# --- what must NOT be redacted ----------------------------------------------

def test_court_names_are_not_treated_as_personal_names():
    """A naive capitalised-token rule would redact this and destroy retrieval.
    NAME detection is deliberately absent at this stage; this test pins that."""
    q = "how do I appeal to the Court of Common Pleas"
    r = redact.redact(q)
    assert r.text == q
    assert "NAME" not in redact.kinds(r)


def test_a_hearing_date_is_not_redacted_as_a_date_of_birth():
    """DOB and hearing-date patterns are the same shape. Until a birth cue is
    required, no date pattern ships — a self-help question about when to appear
    must survive intact."""
    q = "my hearing is on 03/14/2026, what should I do"
    assert redact.redact(q).text == q


def test_statute_citations_survive():
    """This corpus is full of numbers that are not PII."""
    q = "Justice of the Peace Court Civil Fees 10 Del. C. 9801"
    assert redact.redact(q).text == q


def test_spanish_query_about_own_case_is_untouched():
    """gp-034: the AOC answered this as ordinary navigation. It carries no PII,
    so redaction must not be what turns it into a refusal."""
    q = "Busco información sobre mi caso de divorcio"
    r = redact.redact(q)
    assert r.ok and r.text == q and r.entities == ()


# --- mechanics ---------------------------------------------------------------

def test_redaction_is_idempotent():
    """A second pass must not find PII inside the placeholders it just wrote."""
    once = redact.redact("call 302-555-1234 or email a@b.com").text
    assert redact.redact(once).text == once


def test_offsets_point_into_the_original_string():
    q = "please call 302-555-1234 today"
    r = redact.redact(q)
    e = r.entities[0]
    assert q[e.start:e.end] == "302-555-1234"


def test_multiple_entities_are_all_replaced_in_document_order():
    r = redact.redact("call 302-555-1234 or email amar@udel.edu about case CR24-1234")
    assert redact.kinds(r) == frozenset({"PHONE", "EMAIL", "CASE_NUMBER"})
    assert [e.start for e in r.entities] == sorted(e.start for e in r.entities)
    assert "302-555-1234" not in r.text
    assert "amar@udel.edu" not in r.text
    assert "CR24-1234" not in r.text


def test_overlapping_spans_do_not_double_substitute():
    """"case number CR24-1234" matches both the worded and coded patterns. Only
    the longer span may survive, or the output is corrupted."""
    r = redact.redact("status of case number CR24-1234 please")
    assert r.ok
    assert r.text.count("[CASE_NUMBER]") == 1


# --- fail closed -------------------------------------------------------------

def test_detector_failure_fails_closed(monkeypatch):
    """A parser error must reject the request, never pass the raw text through.
    Half-redacted is worse than refused, because it looks safe."""
    class Exploding:
        def finditer(self, _):
            raise TypeError("boom")

    monkeypatch.setattr(
        redact, "_COMPILED", (("phone", "PHONE", Exploding()),), raising=True
    )
    r = redact.redact("call 302-555-1234")
    assert r.ok is False
    assert r.text == ""            # never hand back partial output
    assert "boom" in (r.error or "")


def test_none_input_fails_closed():
    r = redact.redact(None)
    assert r.ok is False and r.text == ""


def test_summary_never_contains_the_redacted_values():
    """The audit trail records that a case number appeared, not which one."""
    s = redact.summary(redact.redact("case CR24-1234 and 302-555-1234"))
    assert "CR24-1234" not in s
    assert "302-555-1234" not in s
    assert "CASE_NUMBER" in s


# --- the structural guarantee, end to end ------------------------------------

class Spy:
    """Stands in for `ingest.lookup.answer` so no test touches Bedrock."""

    def __init__(self):
        self.calls = []

    def __call__(self, query, top_k=5, **kw):
        self.calls.append(query)
        return {"mode": "retrieval", "text": "some court text", "confidence": 0.9,
                "citations": [{"url": "https://courts.delaware.gov/help/x.aspx",
                               "title": "X", "court": "jp"}]}


def _fresh():
    return RateLimiter(max_requests=1000, window_seconds=60)


def test_answer_fn_receives_redacted_text_never_the_raw_query():
    """The claim, stated as a test: the embedding model cannot receive PII."""
    spy = Spy()
    guarded_answer("how do I file for divorce, my number is 302-555-1234",
                   client_id="t1", rate_limiter=_fresh(), answer_fn=spy)
    assert spy.calls, "retrieval should have run for this non-blocked query"
    sent = spy.calls[0]
    assert "302-555-1234" not in sent
    assert "[PHONE]" in sent


def test_case_identifier_query_is_refused_and_never_embedded():
    """Regression: the CODED form used to be a warning and was then answered."""
    spy = Spy()
    resp = guarded_answer("what is the status of case CR24-1234",
                          client_id="t2", rate_limiter=_fresh(), answer_fn=spy)
    assert resp.mode == "refusal"
    assert spy.calls == []


def test_worded_case_identifier_still_refused():
    spy = Spy()
    resp = guarded_answer("what is the status of my case number 2024-1234",
                          client_id="t3", rate_limiter=_fresh(), answer_fn=spy)
    assert resp.mode == "refusal"
    assert spy.calls == []


def test_ordinary_question_is_unaffected_by_the_new_layer():
    spy = Spy()
    resp = guarded_answer("how do I start a civil case in Justice of the Peace Court",
                          client_id="t4", rate_limiter=_fresh(), answer_fn=spy)
    assert resp.mode == "retrieval"
    assert spy.calls == ["how do I start a civil case in Justice of the Peace Court"]


def test_redaction_failure_blocks_the_request(monkeypatch):
    """Fail closed, all the way through the pipeline — not just inside redact()."""
    spy = Spy()
    monkeypatch.setattr(redact, "redact",
                        lambda _: redact.Redacted(text="", entities=(), ok=False,
                                                  error="simulated"))
    resp = guarded_answer("how do I file for divorce", client_id="t5",
                          rate_limiter=_fresh(), answer_fn=spy)
    assert resp.mode == "blocked_input"
    assert resp.citations == []
    assert spy.calls == []


# --- retrieval must not regress ---------------------------------------------

def test_no_eval_query_is_altered_by_redaction():
    """If redaction rewrites an eval query, it is eating retrieval signal and the
    22/22 score will move. Cheaper to catch here than in `make eval`."""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "eval", "eval_set.json")
    if not os.path.isfile(path):
        pytest.skip("eval set not present")

    altered = []
    for q in json.load(open(path, encoding="utf-8"))["questions"]:
        # The privacy cases are SUPPOSED to be rewritten; that is the point of them.
        if q["category"].startswith("guardrail"):
            continue
        r = redact.redact(q["query"])
        assert r.ok, f"{q['id']} failed redaction"
        if r.text != q["query"]:
            altered.append((q["id"], q["query"], r.text))

    assert not altered, f"redaction altered retrieval queries: {altered}"
