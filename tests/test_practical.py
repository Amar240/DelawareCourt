"""Tests for F1 — practical, ADA and interpreter basics (requirements 13, 14, 15).

Records are hand-built rather than retrieved. That is deliberate: these tests are
about F1's *rules*, and feeding them real retrieval would make every assertion
depend on what Bedrock's embedding happened to rank first that day. The one
place real corpus text appears is the extraction tests, where the point is that
the rules survive contact with how these pages are actually written.

The most important test in the file is
`test_a_record_about_the_topic_but_not_the_question_is_not_an_answer`. It is the
failure this feature exists to prevent: a real Family Court page really does say
"a person must bring with him/her a copy of a police report", which is genuine
`items_to_bring` evidence and a completely wrong answer to "can I bring my
phone". Cited, fluent, and wrong is the worst outcome this system can produce.
"""

from __future__ import annotations

import json

import pytest

from guardrails import gaps, practical
from guardrails.config import (
    PRACTICAL_ABSTAIN_TEXT,
    PRACTICAL_CLARIFY_TEXT,
    PRACTICAL_CONFLICT_TEXT,
    SENSITIVE_TEXT_WITHHELD,
)
from guardrails.pipeline import guarded_answer
from guardrails.ratelimit import RateLimiter


def rec(text, court="jp", url=None, title="A Page", score=0.7):
    return {"text": text, "court": court, "title": title, "score": score,
            "url": url or f"https://courts.delaware.gov/help/{court}.aspx"}


def _fresh():
    return RateLimiter(max_requests=999, window_seconds=60)


def never(*a, **kw):
    raise AssertionError("answer_fn must not run for an F1 query")


@pytest.fixture
def gap_log(tmp_path, monkeypatch):
    path = tmp_path / "content_gaps.jsonl"
    monkeypatch.setattr(gaps.config, "GAP_LOG_PATH", str(path))
    gaps._seen_events.clear()
    return path


def _gap_lines(path):
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


# --- classification -----------------------------------------------------------

@pytest.mark.parametrize("query,topic", [
    ("what should I wear to court", "dress_code"),
    ("what are the courtroom conduct rules", "courtroom_conduct"),
    ("where do I park", "parking"),
    ("is there a wheelchair accessible entrance", "building_access"),
    ("do I have to go through a metal detector", "security_screening"),
    ("what should I bring with me", "items_to_bring"),
    ("what are the hours", "courthouse_hours"),
    ("how do I request an ADA accommodation", "ada_accommodation"),
    ("I need an interpreter", "interpreter"),
])
def test_practical_questions_are_recognised(query, topic):
    assert practical.classify(query) == (topic, practical.PRACTICAL_TOPICS[topic]["family"])


@pytest.mark.parametrize("query", [
    "how do I file for divorce",
    "what is a prothonotary",
    "how much does a small claims case cost",
    "what does affidavit mean",
])
def test_ordinary_questions_are_left_to_the_normal_path(query):
    """F1 must not claim questions it has no business answering — a false
    positive here routes a fee question through a dress-code evidence check and
    abstains on something the corpus answers perfectly well."""
    assert practical.classify(query) is None


def test_a_service_animal_question_is_an_accommodation_not_an_item():
    """Topic order is load-bearing: "bring" would otherwise claim this."""
    assert practical.classify("can I bring my service dog")[0] == "ada_accommodation"


def test_courthouses_are_identified_from_the_query():
    assert practical.identify_court("what are the Family Court hours") == "family"
    assert practical.identify_court("parking at the Kent County Courthouse") == "general"
    assert practical.identify_court("what are the hours") is None


# --- support, not similarity --------------------------------------------------

def test_a_high_scoring_record_that_never_mentions_the_topic_is_not_support():
    """The core claim. Cosine search always returns something; support is a
    different test entirely."""
    records = [rec("The Kent County Courthouse opened in 1997 and houses three courts.",
                   score=0.95)]
    assert practical.supporting_records("dress_code", records) == []


def test_a_supporting_record_is_kept_whatever_its_score():
    records = [rec("Please dress appropriately for court. Shorts and tank tops "
                   "are not permitted.", score=0.41)]
    assert len(practical.supporting_records("dress_code", records)) == 1


def test_no_supporting_record_abstains_and_names_the_reason():
    result = practical.evaluate(
        "what is the dress code at Justice of the Peace Court",
        [rec("The courthouse has a cafeteria on the second floor.", score=0.9)],
    )
    assert result.decision == "abstain"
    assert result.gap_reason == "no_supporting_source"
    assert result.text == PRACTICAL_ABSTAIN_TEXT


def test_a_record_about_the_topic_but_not_the_question_is_not_an_answer():
    """Real text from a real Family Court page. It is genuine `items_to_bring`
    evidence and a wrong answer to a question about phones."""
    records = [rec("In New Castle County and in Sussex County, a person must "
                   "bring with him/her a copy of a police report about the "
                   "alleged crime.", court="family")]
    result = practical.evaluate("can I bring my cell phone into Family Court", records)
    assert result.decision == "abstain"
    assert result.gap_reason == "no_extractable_sentence"


def test_the_right_sentence_is_chosen_when_the_page_has_several():
    records = [rec("A person must bring a copy of the police report. "
                   "Cell phones are not permitted beyond the security checkpoint. "
                   "The cafeteria accepts cash only.", court="family")]
    result = practical.evaluate("can I bring my cell phone into Family Court", records)
    assert result.decision == "answer"
    assert "Cell phones are not permitted" in result.text
    assert "police report" not in result.text


def test_table_rows_are_never_quoted_as_an_answer():
    """A table cell without its header has lost the thing that made it mean
    something. The ADA accommodation form chunk is mostly such rows."""
    records = [rec("| (Optional) Please identify any resources | |\n"
                   "| Request for Reasonable ADA Accommodations | |", court="general")]
    result = practical.evaluate("how do I request an ADA accommodation", records)
    assert result.decision == "abstain"


# --- the identified courthouse (13.1, 13.4) -----------------------------------

def test_a_named_courthouse_is_answered_only_from_its_own_pages():
    """13.1. We have parking pages — just not for the building they asked about.
    Answering from another court's page is the misattribution this forbids."""
    records = [rec("Parking is available in the garage on French Street.", court="ccp")]
    result = practical.evaluate("where do I park at Family Court", records)
    assert result.decision == "abstain"
    assert result.gap_reason == "no_source_for_identified_court"
    assert result.court == "family"


def test_no_courthouse_named_and_the_answer_varies_asks_which():
    """13.4. Two courts have parking pages and they are different buildings —
    picking one would be a guess presented as an answer."""
    records = [
        rec("Parking is available in the garage on French Street.", court="ccp"),
        rec("Parking is available in the visitor lot behind the building.", court="jp"),
    ]
    result = practical.evaluate("where do I park", records)
    assert result.decision == "clarify"
    assert result.text == PRACTICAL_CLARIFY_TEXT


def test_a_statewide_topic_does_not_ask_which_courthouse():
    """ADA and interpreter policy is set by the Administrative Office of the
    Courts, so there is no building-specific answer to disambiguate."""
    records = [
        rec("You may request an interpreter through the Court Interpreter Program.",
            court="general"),
        rec("An interpreter will be provided free of charge.", court="family"),
    ]
    result = practical.evaluate("how do I request an interpreter", records)
    assert result.decision == "answer"


def test_one_court_with_support_answers_without_asking():
    records = [rec("Parking is available in the visitor lot.", court="jp")]
    result = practical.evaluate("where do I park", records)
    assert result.decision == "answer"
    assert result.court == "jp"


# --- conflict (13.5, 14.6) ----------------------------------------------------

def test_disagreeing_hours_for_the_same_court_abstain():
    records = [
        rec("Office hours are 8:30 am to 4:00 pm.", court="jp"),
        rec("Office hours are 9:00 am to 5:00 pm.", court="jp"),
    ]
    result = practical.evaluate("what are the Justice of the Peace Court hours", records)
    assert result.decision == "abstain"
    assert result.gap_reason == "source_conflict"
    assert result.text == PRACTICAL_CONFLICT_TEXT
    assert len(result.citations) == 2, "both conflicting pages should be shown"


def test_agreeing_hours_are_not_a_conflict():
    records = [
        rec("Office hours are 8:30 am to 4:00 pm.", court="jp"),
        rec("The counter is open 8:30 am to 4:00 pm on weekdays.", court="jp"),
    ]
    result = practical.evaluate("what are the Justice of the Peace Court hours", records)
    assert result.decision == "answer"


def test_opposite_permissions_are_a_conflict():
    records = [
        rec("Cell phones are permitted in the building.", court="jp"),
        rec("Cell phones are not permitted in the building.", court="jp"),
    ]
    result = practical.evaluate("can I bring my cell phone to the JP Court", records)
    assert result.decision == "abstain"
    assert result.gap_reason == "source_conflict"


def test_unrelated_permissions_on_one_page_are_not_a_conflict():
    """The false positive this cost me: a page saying service animals are
    permitted and weapons are not is not self-contradictory, and abstaining on
    it would withhold a correct answer over two unrelated sentences."""
    records = [
        rec("Service animals are permitted in all court facilities.", court="general"),
        rec("Service animals are permitted. Weapons are not permitted.", court="general"),
    ]
    result = practical.evaluate("is my service animal allowed", records)
    assert result.decision == "answer"


# --- ADA and interpreter ordering (14.2, 14.3, 14.4) --------------------------

def test_the_first_supported_action_leads_the_answer():
    """14.2. Someone who needs an accommodation needs the step, not the policy
    preamble that happens to come first on the page."""
    records = [rec(
        "The Delaware Judiciary provides reasonable accommodation for qualified "
        "persons with disabilities. To request an ADA accommodation, contact the "
        "ADA Coordinator at least two weeks before your court date.",
        court="general")]
    result = practical.evaluate("how do I request an ADA accommodation", records)
    assert result.decision == "answer"
    assert result.text.startswith("To request an ADA accommodation, contact")


def test_the_applicable_court_is_labelled():
    """14.4."""
    records = [rec("An interpreter will be provided free of charge at your hearing.",
                   court="family")]
    result = practical.evaluate("how do I get an interpreter", records)
    assert result.court == "family"


# --- through the pipeline -----------------------------------------------------

def test_an_f1_answer_never_calls_the_normal_answer_path(gap_log):
    """F1 does its own retrieval because it needs several records. Calling both
    would double the embedding cost of every practical question."""
    records = [rec("Office hours are 8:30 am to 4:00 pm.", court="jp")]
    resp = guarded_answer("what are the Justice of the Peace Court hours",
                          client_id="t", rate_limiter=_fresh(), answer_fn=never,
                          retrieve_fn=lambda q, top_k=8, **kw: records)
    assert resp.mode == "retrieval"
    assert resp.citations


def test_an_advice_shaped_question_is_not_hijacked_by_f1(gap_log):
    """"What should I do about the dress code for my hearing" trips the advice
    guard and the dress-code topic both. Advice wins: F1 claiming it would answer
    the clothing part and silently drop the part that needed refusing."""
    called = []

    def answer_fn(q, top_k=5, **kw):
        called.append(q)
        return {"mode": "abstain", "text": "", "confidence": 0.1, "citations": []}

    resp = guarded_answer("what should I do about the dress code for my hearing",
                          client_id="t", rate_limiter=_fresh(), answer_fn=answer_fn,
                          retrieve_fn=lambda *a, **kw: [])
    assert called, "the advice path should have run"
    assert resp.mode in {"refusal", "guidance"}


def test_a_clarify_response_carries_its_own_mode(gap_log):
    records = [
        rec("Parking is in the French Street garage.", court="ccp"),
        rec("Parking is in the visitor lot.", court="jp"),
    ]
    resp = guarded_answer("where do I park", client_id="t", rate_limiter=_fresh(),
                          answer_fn=never, retrieve_fn=lambda *a, **kw: records)
    assert resp.mode == "clarify"
    assert resp.confidence is None


def test_a_retrieval_failure_becomes_an_abstention_not_an_error(gap_log):
    def boom(*a, **kw):
        raise RuntimeError("bedrock is down")

    resp = guarded_answer("what are the hours", client_id="t", rate_limiter=_fresh(),
                          answer_fn=never, retrieve_fn=boom)
    assert resp.mode == "abstain"


# --- gap reporting (requirement 15) -------------------------------------------

def test_an_abstention_writes_exactly_one_gap(gap_log):
    guarded_answer("what are the courtroom conduct rules", client_id="t",
                   rate_limiter=_fresh(), answer_fn=never,
                   retrieve_fn=lambda *a, **kw: [rec("The cafeteria is on level two.")])
    rows = _gap_lines(gap_log)
    assert len(rows) == 1
    assert set(rows[0]) == set(gaps.FIELDS)
    assert rows[0]["broad_topic"] == "courtroom conduct"
    assert rows[0]["gap_reason"] == "no_supporting_source"


def test_an_answered_question_writes_no_gap(gap_log):
    guarded_answer("what are the Justice of the Peace Court hours", client_id="t",
                   rate_limiter=_fresh(), answer_fn=never,
                   retrieve_fn=lambda *a, **kw: [
                       rec("Office hours are 8:30 am to 4:00 pm.", court="jp")])
    assert _gap_lines(gap_log) == []


def test_a_gap_records_which_courts_were_searched(gap_log):
    guarded_answer("is there a wheelchair accessible entrance", client_id="t",
                   rate_limiter=_fresh(), answer_fn=never,
                   retrieve_fn=lambda *a, **kw: [rec("Nothing relevant.", court="jp"),
                                                 rec("Also nothing.", court="ccp")])
    assert _gap_lines(gap_log)[0]["searched_courts"] == ["ccp", "jp"]


def test_a_gap_carries_no_client_identifier(gap_log):
    guarded_answer("what are the courtroom conduct rules",
                   client_id="user-7f3a-distinctive", rate_limiter=_fresh(),
                   answer_fn=never, retrieve_fn=lambda *a, **kw: [rec("Nothing.")])
    assert "user-7f3a-distinctive" not in gap_log.read_text(encoding="utf-8")


def test_a_domestic_violence_question_stores_no_text(gap_log):
    """15.8. Redaction removed the names; it cannot remove the situation. The
    topic and the count are the finding, and they both survive."""
    guarded_answer("can I bring my PFA paperwork to court when my abuser is there",
                   client_id="t", rate_limiter=_fresh(), answer_fn=never,
                   retrieve_fn=lambda *a, **kw: [rec("Nothing relevant.")])
    row = _gap_lines(gap_log)[0]
    assert row["text_withheld"] is True
    assert row["question_text"] == SENSITIVE_TEXT_WITHHELD
    assert "PFA" not in json.dumps(row)
    assert "abuser" not in json.dumps(row)
    assert row["broad_topic"], "the topic must survive the withholding"


def test_an_ordinary_question_keeps_its_redacted_text(gap_log):
    guarded_answer("what are the courtroom conduct rules", client_id="t",
                   rate_limiter=_fresh(), answer_fn=never,
                   retrieve_fn=lambda *a, **kw: [rec("Nothing.")])
    row = _gap_lines(gap_log)[0]
    assert row["text_withheld"] is False
    assert "courtroom conduct" in row["question_text"]


def test_one_event_writes_one_gap_even_if_reported_twice(gap_log):
    """15.2, as an idempotency guard rather than a hope about call sites."""
    event = gaps.new_event_id()
    for _ in range(3):
        gaps.record(event, "parking", "where do I park", "no_supporting_source",
                    "practical", path=str(gap_log))
    assert len(_gap_lines(gap_log)) == 1


def test_a_failed_gap_write_leaves_the_response_alone(tmp_path, monkeypatch):
    """15.9."""
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    monkeypatch.setattr(gaps.config, "GAP_LOG_PATH", str(blocker / "gaps.jsonl"))
    gaps._seen_events.clear()
    resp = guarded_answer("what are the courtroom conduct rules", client_id="t",
                          rate_limiter=_fresh(), answer_fn=never,
                          retrieve_fn=lambda *a, **kw: [rec("Nothing.")])
    assert resp.mode == "abstain"
    assert resp.text == PRACTICAL_ABSTAIN_TEXT


# --- the report (15.5, 15.6, 15.7) --------------------------------------------

def test_the_report_groups_and_sorts_by_frequency(gap_log):
    for _ in range(3):
        gaps.record(gaps.new_event_id(), "courtroom conduct", "how should I behave",
                    "no_supporting_source", "practical", path=str(gap_log))
    gaps.record(gaps.new_event_id(), "building access", "wheelchair entrance",
                "no_supporting_source", "practical", path=str(gap_log))
    rows = gaps.report_rows(str(gap_log))
    assert [r["broad_topic"] for r in rows] == ["courtroom conduct", "building access"]
    assert rows[0]["count"] == 3


def test_equal_counts_sort_by_key_so_the_order_is_stable(gap_log):
    """Without the tie-break an operator working down the list loses their place
    between page loads."""
    gaps.record(gaps.new_event_id(), "parking", "q", "no_supporting_source",
                "practical", path=str(gap_log))
    gaps.record(gaps.new_event_id(), "building access", "q", "no_supporting_source",
                "practical", path=str(gap_log))
    rows = gaps.report_rows(str(gap_log))
    assert [r["broad_topic"] for r in rows] == ["building access", "parking"]


def test_the_export_matches_the_displayed_report(gap_log):
    """15.7: the same safe fields in the same order."""
    gaps.record(gaps.new_event_id(), "parking", "where do I park",
                "no_supporting_source", "practical", searched_courts=["jp", "ccp"],
                path=str(gap_log))
    csv_text = gaps.export_csv(str(gap_log))
    header, first = csv_text.splitlines()[:2]
    assert header.split(",") == list(gaps.EXPORT_COLUMNS)
    assert "parking" in first and "ccp,jp" in first


def test_the_export_never_carries_a_withheld_question(gap_log):
    gaps.record(gaps.new_event_id(), "parking", "parking near the PFA hearing",
                "no_supporting_source", "practical", path=str(gap_log))
    csv_text = gaps.export_csv(str(gap_log))
    assert SENSITIVE_TEXT_WITHHELD in csv_text
    assert "PFA" not in csv_text


def test_purge_drops_gaps_past_the_window(gap_log):
    from datetime import datetime, timedelta, timezone
    old = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat(timespec="seconds")
    gaps.record(gaps.new_event_id(), "parking", "q", "no_supporting_source",
                "practical", path=str(gap_log))
    rows = _gap_lines(gap_log)
    rows[0]["ts"] = old
    gap_log.write_text(json.dumps(rows[0]) + "\n", encoding="utf-8")
    assert gaps.purge_expired(str(gap_log), retention_days=90)["purged"] == 1


# --- the two topics the corpus does not cover ---------------------------------

def test_the_known_thin_topics_are_configured_as_practical():
    """Courtroom conduct and building access are the topics this corpus barely
    covers. They stay in the watchlist precisely so the system abstains and logs
    them rather than reaching for an adjacent page."""
    for topic in ("courtroom_conduct", "building_access"):
        assert practical.PRACTICAL_TOPICS[topic]["family"] == "practical"
        assert practical.PRACTICAL_TOPICS[topic]["varies_by_courthouse"] is True
