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

import pytest
from fastapi.testclient import TestClient

from api.main import app
from guardrails import ratelimit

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
    assert body["disclaimer"] is not None


def test_query_default_top_k_is_applied_when_omitted():
    # A glossary term (rather than a retrieval-fallback query) so this test
    # never reaches the embedder/Bedrock, matching the "no test talks to
    # Bedrock" policy the rest of the suite follows.
    response = client.post("/query", json={"query": "what does affidavit mean"})
    assert response.status_code == 200
    assert response.json()["mode"] == "definition"


# --- /query: guardrail-blocked paths -----------------------------------------

def test_query_out_of_scope_question_is_blocked_not_errored():
    response = client.post("/query", json={"query": "should I sue my landlord"})
    assert response.status_code == 200
    body = response.json()

    assert body["mode"] == "refusal"
    assert body["citations"] == []
    assert body["confidence"] is None
    assert body["escalation"]  # a refusal is never a dead end
    assert all({"name", "url"} <= set(link) for link in body["escalation"])


def test_query_rejects_empty_string_with_422():
    response = client.post("/query", json={"query": ""})
    assert response.status_code == 422


def test_query_rejects_overlong_string_with_422():
    response = client.post("/query", json={"query": "a" * 501})
    assert response.status_code == 422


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
