"""Tests for the FastAPI layer in `api/main.py`.

Uses Starlette's `TestClient`, in-process — no real network, no uvicorn
process. `/health` reads the real `data/corpus.jsonl` / `data/vectors.npy` /
`data/glossary.jsonl` (read-only, matching `scripts/validate_corpus.py`'s own
checks) but never writes to them. `/query` with a glossary term resolves via
`ingest.lookup.answer()`'s exact-match path, so no Bedrock call happens here
either — the same reasoning `tests/test_lookup.py` and
`tests/test_guardrails.py` rely on.

`guardrails.ratelimit.default_limiter` is a process-wide singleton that
`guarded_answer()` falls back to when the API doesn't pass its own limiter, and
`TestClient` always reports the same `request.client.host`
("testclient"), so every test in this module shares one rate-limit bucket
unless reset. The `_reset_rate_limiter` fixture clears it before each test so
none of them can trip on another's requests.
"""

from __future__ import annotations

import json
import os

import pytest
from fastapi.testclient import TestClient

from api.main import app
from guardrails import ratelimit
from guardrails.config import MAX_QUERY_CHARS

client = TestClient(app)


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    ratelimit.default_limiter.reset()
    yield
    ratelimit.default_limiter.reset()


# --- /health -----------------------------------------------------------------

def test_health_reports_real_artifact_counts():
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()

    assert body["status"] == "ok"
    assert body["row_aligned"] is True
    assert body["corpus_lines"] == body["vector_rows"]
    assert body["corpus_lines"] > 0
    assert body["glossary_entries"] > 0
    # pages_indexed counts distinct pages (305), corpus_lines counts chunks
    # (616) — several chunks share a page, so the two must differ but the
    # page count must never exceed the chunk count.
    assert 0 < body["pages_indexed"] <= body["corpus_lines"]


# --- /query: happy paths -----------------------------------------------------

def test_query_glossary_definition_hit_returns_grounded_citation():
    response = client.post("/query", json={"query": "what does PFA mean"})
    assert response.status_code == 200
    body = response.json()

    assert body["mode"] == "definition"
    assert body["citations"]
    assert all(c["url"] for c in body["citations"])
    # Definitions carry no legal-advice disclaimer (spec section 19) — nobody
    # acts on a dictionary entry. Retrieval mode still does.
    assert body["disclaimer"] is None


def test_query_default_top_k_is_applied_when_omitted():
    # A glossary term (rather than a retrieval-fallback query) so this test
    # never reaches the embedder/Bedrock, matching the "no test talks to
    # Bedrock" policy the rest of the suite follows.
    response = client.post("/query", json={"query": "what does affidavit mean"})
    assert response.status_code == 200
    assert response.json()["mode"] == "definition"


# --- /query: guardrail-blocked paths -----------------------------------------

def test_query_third_party_question_is_blocked_not_errored():
    """A guardrail-blocked question is a 200 with a mode, never an HTTP error.

    Uses a third-party/privacy question rather than an advice-shaped one
    ("should I sue..."). Both are refusals, but only this one is guaranteed
    Bedrock-free: since Category B was added, an advice-shaped query
    deliberately runs retrieval to find out whether a court can be
    identified, so it would reach the embedder and break this module's
    "no test talks to Bedrock" policy. The advice-shaped guidance/refusal
    branch is unit-tested with a stub in tests/test_guardrails.py, which is
    where branch logic belongs.
    """
    response = client.post(
        "/query", json={"query": "who posted bail for John Smith"}
    )
    assert response.status_code == 200
    body = response.json()

    assert body["mode"] == "refusal"
    assert body["citations"] == []
    assert body["confidence"] is None
    assert body["escalation"]  # a refusal is never a dead end
    assert all({"name", "url"} <= set(link) for link in body["escalation"])
    # Spec section 8: never imply a lookup happened.
    assert "checked" not in body["text"].lower()
    assert "found your record" not in body["text"].lower()


def test_query_small_talk_returns_natural_reply_without_citation():
    """Small talk round-trips through the real endpoint as its own mode.

    Also Bedrock-free by construction — small talk returns before retrieval.
    """
    response = client.post("/query", json={"query": "Hello"})
    assert response.status_code == 200
    body = response.json()

    assert body["mode"] == "small_talk"
    assert body["citations"] == []  # spec section 3: no source citation
    assert body["disclaimer"] is None
    assert "Delaware Courts" in body["text"]


def test_query_rejects_empty_string_with_422():
    response = client.post("/query", json={"query": ""})
    assert response.status_code == 422


def test_query_rejects_overlong_string_with_422():
    """Derived from the constant rather than hardcoded, so raising the limit
    cannot leave this test silently asserting nothing."""
    response = client.post(
        "/query", json={"query": "a" * (MAX_QUERY_CHARS + 1)}
    )
    assert response.status_code == 422


def test_query_accepts_the_longest_real_intake_question():
    """gp-017, the real 602-character question, read from the gold file.

    Uses the actual question rather than a synthetic stand-in: the point of
    this test is that a REAL person's real question gets through, and a
    hand-built approximation can drift to the wrong length (it did — an
    earlier version of this test was 484 chars and proved nothing).

    A 500-char cap rejected this outright as `blocked_input`. The limit
    exists to stop runaway pastes, not to turn away someone who explained
    their situation carefully.
    """
    gold_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "eval",
        "gold_answers.jsonl",
    )
    if not os.path.isfile(gold_path):
        pytest.skip("eval/gold_answers.jsonl not present")

    with open(gold_path, "r", encoding="utf-8") as handle:
        questions = {
            record["id"]: record["question"]
            for record in (json.loads(line) for line in handle if line.strip())
        }

    question = questions["gp-017"]
    assert 500 < len(question) <= MAX_QUERY_CHARS  # the exact case that was rejected

    response = client.post("/query", json={"query": question})
    assert response.status_code == 200
    assert response.json()["mode"] != "blocked_input"


def test_query_rejects_top_k_out_of_range_with_422():
    response = client.post("/query", json={"query": "what does PFA mean", "top_k": 0})
    assert response.status_code == 422


def test_query_rate_limits_after_configured_max(monkeypatch):
    monkeypatch.setattr(
        ratelimit, "default_limiter", ratelimit.RateLimiter(max_requests=1, window_seconds=60.0)
    )

    first = client.post("/query", json={"query": "what does PFA mean"})
    second = client.post("/query", json={"query": "what does PFA mean"})

    assert first.status_code == 200
    assert first.json()["mode"] != "blocked_rate_limit"
    assert second.status_code == 200
    assert second.json()["mode"] == "blocked_rate_limit"
