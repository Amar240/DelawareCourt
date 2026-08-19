"""Tests for the F3 question log.

Two claims, and they pull in opposite directions:

1. The log records enough to find content gaps — the question, the mode, the
   citation — so `unmet_demand()` is a real feed rather than a demo.
2. The log records nothing that identifies who asked, and cannot be joined to
   the application log that does. The privacy tests here are written as
   *absence* assertions over the whole serialized line, not over a field list,
   so a future field that happens to carry an identifier fails them.

`redact.py` fails closed; this fails open. The fail-soft tests are as
load-bearing as the rest: a broken log must never cost a user their answer.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone

import pytest

from guardrails import config, questionlog
from guardrails.pipeline import guarded_answer
from guardrails.ratelimit import RateLimiter


# --- helpers -----------------------------------------------------------------

class Spy:
    """Stands in for `ingest.lookup.answer` so no test touches Bedrock."""

    def __init__(self, mode="retrieval", confidence=0.9, citations=None):
        self.calls = []
        self.mode = mode
        self.confidence = confidence
        self.citations = citations if citations is not None else [
            {"url": "https://courts.delaware.gov/help/fees/jpfees.aspx",
             "title": "JP Fees", "court": "jp", "section": "help"}
        ]

    def __call__(self, query, top_k=5, **kw):
        self.calls.append(query)
        return {"mode": self.mode, "text": "some court text",
                "confidence": self.confidence, "citations": self.citations}


def _fresh():
    return RateLimiter(max_requests=1000, window_seconds=60)


def _lines(path):
    if not os.path.isfile(path):
        return []
    return [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()]


def _write(path, entries):
    with open(path, "w", encoding="utf-8") as fh:
        for e in entries:
            fh.write(json.dumps(e) + "\n")


def _iso(days_ago):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(timespec="seconds")


# --- record ------------------------------------------------------------------

def test_record_writes_one_line_with_exactly_the_published_fields(question_log_tmp):
    assert questionlog.record("how much is a JP civil filing fee", "retrieval",
                              confidence=0.81,
                              citations=[{"url": "https://x/y.aspx", "court": "jp",
                                          "section": "help"}])
    rows = _lines(question_log_tmp)
    assert len(rows) == 1
    # Exactly the published shape: no more (a leaked field), no fewer (a
    # silently dropped one). FIELDS is the contract; this asserts against it.
    assert set(rows[0]) == set(questionlog.FIELDS)


def test_record_appends_rather_than_overwrites(question_log_tmp):
    questionlog.record("q1", "abstain")
    questionlog.record("q2", "retrieval")
    assert [r["query"] for r in _lines(question_log_tmp)] == ["q1", "q2"]


def test_record_creates_the_log_directory(tmp_path, monkeypatch):
    nested = tmp_path / "deep" / "deeper" / "question_log.jsonl"
    monkeypatch.setattr(config, "QUESTION_LOG_PATH", str(nested))
    assert questionlog.record("q", "abstain")
    assert nested.is_file()


def test_record_honours_the_disabled_switch(question_log_tmp, monkeypatch):
    monkeypatch.setattr(config, "QUESTION_LOG_ENABLED", False)
    assert questionlog.record("q", "abstain") is False
    assert not os.path.exists(question_log_tmp)


def test_answered_flag_tracks_whether_content_was_returned(question_log_tmp):
    for mode in ("definition", "retrieval", "guidance"):
        questionlog.record("q", mode)
    for mode in ("abstain", "refusal", "blocked_input", "small_talk"):
        questionlog.record("q", mode)
    rows = _lines(question_log_tmp)
    assert [r["answered"] for r in rows] == [True, True, True, False, False, False, False]


def test_missing_citations_do_not_break_the_record(question_log_tmp):
    """Abstentions have no citation, and they are the rows that matter most."""
    assert questionlog.record("something nobody wrote a page about", "abstain")
    row = _lines(question_log_tmp)[0]
    assert row["citation_url"] is None and row["court"] is None


# --- fail soft ---------------------------------------------------------------

def test_a_broken_log_path_returns_false_instead_of_raising(tmp_path, monkeypatch, caplog):
    """The whole fail-soft contract in one test: losing an analytics row must
    never become an exception on the request path."""
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("i am a file")
    monkeypatch.setattr(config, "QUESTION_LOG_PATH", str(blocker / "sub" / "log.jsonl"))
    with caplog.at_level(logging.WARNING, logger="guardrails.questionlog"):
        assert questionlog.record("q", "abstain") is False
    assert "question log write failed" in caplog.text


def test_read_all_skips_malformed_lines_rather_than_failing(question_log_tmp):
    with open(question_log_tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": _iso(1), "query": "good", "mode": "abstain"}) + "\n")
        fh.write("{ this is not json\n")
        fh.write("\n")
        fh.write(json.dumps({"ts": _iso(0), "query": "also good", "mode": "abstain"}) + "\n")
    assert [e["query"] for e in questionlog.read_all(str(question_log_tmp))] == \
        ["good", "also good"]


def test_read_all_on_a_missing_file_is_empty_not_an_error(tmp_path):
    assert questionlog.read_all(str(tmp_path / "nope.jsonl")) == []


# --- the views ---------------------------------------------------------------

def test_unmet_demand_counts_only_the_questions_we_could_not_answer(question_log_tmp):
    _write(question_log_tmp, [
        {"ts": _iso(3), "query": "what is a prothonotary", "mode": "abstain"},
        {"ts": _iso(2), "query": "what is a prothonotary", "mode": "abstain"},
        {"ts": _iso(1), "query": "what is a prothonotary", "mode": "abstain"},
        {"ts": _iso(2), "query": "can I bring my dog to court", "mode": "abstain"},
        {"ts": _iso(1), "query": "how much is a JP filing fee", "mode": "retrieval"},
        {"ts": _iso(1), "query": "what is a PFA", "mode": "definition"},
    ])
    rows = questionlog.unmet_demand(str(question_log_tmp))
    assert [r["query"] for r in rows] == ["what is a prothonotary",
                                          "can I bring my dog to court"]
    assert rows[0]["count"] == 3
    assert rows[0]["last_seen"] == _iso(1)


def test_unmet_demand_groups_case_insensitively(question_log_tmp):
    _write(question_log_tmp, [
        {"ts": _iso(2), "query": "What is a Prothonotary", "mode": "abstain"},
        {"ts": _iso(1), "query": "what is a prothonotary", "mode": "abstain"},
    ])
    rows = questionlog.unmet_demand(str(question_log_tmp))
    assert len(rows) == 1 and rows[0]["count"] == 2


def test_unmet_demand_includes_refusals_because_they_are_also_unmet(question_log_tmp):
    _write(question_log_tmp, [
        {"ts": _iso(1), "query": "should I plead guilty", "mode": "refusal"},
    ])
    rows = questionlog.unmet_demand(str(question_log_tmp))
    assert rows and rows[0]["modes"] == ["refusal"]


def test_unmet_demand_respects_its_limit(question_log_tmp):
    _write(question_log_tmp, [
        {"ts": _iso(1), "query": f"question {i}", "mode": "abstain"} for i in range(20)
    ])
    assert len(questionlog.unmet_demand(str(question_log_tmp), limit=5)) == 5


def test_summary_reports_the_answered_rate(question_log_tmp):
    _write(question_log_tmp, [
        {"ts": _iso(2), "query": "a", "mode": "retrieval", "answered": True},
        {"ts": _iso(2), "query": "b", "mode": "definition", "answered": True},
        {"ts": _iso(1), "query": "c", "mode": "abstain", "answered": False},
        {"ts": _iso(1), "query": "d", "mode": "refusal", "answered": False},
    ])
    s = questionlog.summary(str(question_log_tmp))
    assert s["total"] == 4 and s["answered"] == 2 and s["unmet"] == 2
    assert s["answered_rate"] == 0.5
    assert s["oldest"] == _iso(2) and s["newest"] == _iso(1)


def test_summary_of_an_empty_log_does_not_divide_by_zero(tmp_path):
    s = questionlog.summary(str(tmp_path / "nope.jsonl"))
    assert s["total"] == 0 and s["answered_rate"] is None


# --- retention ---------------------------------------------------------------

def test_purge_drops_entries_past_the_window_and_keeps_the_rest(question_log_tmp):
    _write(question_log_tmp, [
        {"ts": _iso(60), "query": "old", "mode": "abstain"},
        {"ts": _iso(31), "query": "just too old", "mode": "abstain"},
        {"ts": _iso(29), "query": "just inside", "mode": "abstain"},
        {"ts": _iso(0), "query": "new", "mode": "abstain"},
    ])
    result = questionlog.purge_expired(str(question_log_tmp), retention_days=30)
    assert result == {"kept": 2, "purged": 2, "retention_days": 30}
    assert [e["query"] for e in _lines(question_log_tmp)] == ["just inside", "new"]


def test_purge_keeps_entries_whose_timestamp_cannot_be_parsed(question_log_tmp):
    """Deleting a record because its date was unreadable is the wrong default —
    the operator should get to see it."""
    _write(question_log_tmp, [
        {"ts": "not a timestamp", "query": "weird", "mode": "abstain"},
        {"query": "no ts at all", "mode": "abstain"},
        {"ts": _iso(90), "query": "genuinely old", "mode": "abstain"},
    ])
    result = questionlog.purge_expired(str(question_log_tmp), retention_days=30)
    assert result["purged"] == 1 and result["kept"] == 2


def test_purge_of_a_missing_file_is_a_no_op(tmp_path):
    r = questionlog.purge_expired(str(tmp_path / "nope.jsonl"), retention_days=30)
    assert r["purged"] == 0 and r["kept"] == 0


def test_purge_leaves_no_temporary_files_behind(question_log_tmp):
    _write(question_log_tmp, [{"ts": _iso(1), "query": "q", "mode": "abstain"}])
    questionlog.purge_expired(str(question_log_tmp), retention_days=30)
    leftovers = [f for f in os.listdir(os.path.dirname(question_log_tmp))
                 if f.endswith(".tmp")]
    assert leftovers == []


# --- privacy: the linkage break ----------------------------------------------

def test_no_client_identifier_reaches_the_log(question_log_tmp):
    """The claim stated as a test. `client_id` is passed to `guarded_answer`;
    asserting over the raw serialized line means a future field cannot smuggle
    it in under a different name."""
    guarded_answer("how much is a JP civil filing fee",
                   client_id="user-7f3a-distinctive",
                   rate_limiter=_fresh(), answer_fn=Spy())
    raw = open(question_log_tmp, encoding="utf-8").read()
    assert "user-7f3a-distinctive" not in raw
    assert "client" not in raw.lower()


def test_the_log_stores_the_redacted_question_never_the_raw_one(question_log_tmp):
    guarded_answer("how do I file for divorce, my number is 302-555-1234",
                   client_id="t", rate_limiter=_fresh(), answer_fn=Spy())
    raw = open(question_log_tmp, encoding="utf-8").read()
    assert "302-555-1234" not in raw
    assert "[PHONE]" in raw
    assert _lines(question_log_tmp)[0]["pii_kinds"] == ["PHONE"]


def test_the_application_log_carries_client_id_but_not_the_question(caplog):
    """The other half of the break. Together with the test above: one store has
    the person, the other has the question, and no line has both."""
    with caplog.at_level(logging.INFO, logger="guardrails"):
        guarded_answer("how do I file for divorce in Family Court",
                       client_id="user-7f3a-distinctive",
                       rate_limiter=_fresh(), answer_fn=Spy())
    request_lines = [r.getMessage() for r in caplog.records
                     if "user-7f3a-distinctive" in r.getMessage()]
    assert request_lines, "the request should still be logged"
    for line in request_lines:
        assert "divorce" not in line.lower()


# --- privacy: pipeline integration -------------------------------------------

def test_an_answered_query_is_recorded_with_its_citation(question_log_tmp):
    guarded_answer("how much is a JP civil filing fee", client_id="t",
                   rate_limiter=_fresh(), answer_fn=Spy())
    row = _lines(question_log_tmp)[0]
    assert row["mode"] == "retrieval" and row["answered"] is True
    assert row["citation_url"].endswith("jpfees.aspx")
    assert row["court"] == "jp"


def test_an_abstention_is_recorded_as_unmet_demand(question_log_tmp):
    guarded_answer("what is a prothonotary", client_id="t", rate_limiter=_fresh(),
                   answer_fn=Spy(mode="abstain", confidence=0.16, citations=[]))
    assert questionlog.unmet_demand(str(question_log_tmp))[0]["count"] == 1


def test_a_refusal_reached_before_retrieval_is_still_recorded(question_log_tmp):
    """Privacy refusals return before `answer_fn`. They are still demand, and
    still worth counting — this asserts the wrapper sees every return path, not
    only the ones that reach the bottom of the function."""
    spy = Spy()
    resp = guarded_answer("what is the status of case CR24-1234", client_id="t",
                          rate_limiter=_fresh(), answer_fn=spy)
    assert resp.mode == "refusal" and not spy.calls
    row = _lines(question_log_tmp)[0]
    assert row["mode"] == "refusal"
    assert "CR24-1234" not in json.dumps(row)


def test_a_rate_limited_request_is_not_recorded(question_log_tmp):
    """Nothing was redacted, so there is nothing honest to log — and a throttled
    request is evidence about a client, not about content demand."""
    limiter = RateLimiter(max_requests=1, window_seconds=60)
    guarded_answer("first one", client_id="rl", rate_limiter=limiter, answer_fn=Spy())
    guarded_answer("second one", client_id="rl", rate_limiter=limiter, answer_fn=Spy())
    assert [r["query"] for r in _lines(question_log_tmp)] == ["first one"]


def test_a_log_failure_does_not_break_the_answer(tmp_path, monkeypatch):
    """The fail-soft contract at the pipeline level."""
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    monkeypatch.setattr(config, "QUESTION_LOG_PATH", str(blocker / "log.jsonl"))
    resp = guarded_answer("how much is a JP civil filing fee", client_id="t",
                          rate_limiter=_fresh(), answer_fn=Spy())
    assert resp.mode == "retrieval" and resp.text


def test_disabling_the_log_leaves_the_pipeline_working(question_log_tmp, monkeypatch):
    monkeypatch.setattr(config, "QUESTION_LOG_ENABLED", False)
    resp = guarded_answer("how much is a JP civil filing fee", client_id="t",
                          rate_limiter=_fresh(), answer_fn=Spy())
    assert resp.mode == "retrieval"
    assert not os.path.exists(question_log_tmp)
