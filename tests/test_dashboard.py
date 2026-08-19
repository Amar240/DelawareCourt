"""Tests for the F3 dashboard API.

Three things worth proving, beyond "the routes return 200":

1. The dashboard did not shadow the API it was mounted alongside. `/query` and
   `/health` still work, because a router registered in the wrong order relative
   to the static mount is a real and silent way to break them.
2. The token gate actually refuses when a token is configured.
3. Nothing that identifies a person reaches these responses — the same absence
   assertion `tests/test_questionlog.py` makes about the store, made again at
   the boundary where it would leave the process.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from api import dashboard
from api.main import app
from guardrails import config as guard_config
from guardrails import gaps, questionlog
from guardrails.pipeline import guarded_answer
from guardrails.ratelimit import RateLimiter


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture(autouse=True)
def clear_health_cache():
    """The corpus cache is module-level and keyed on file mtime, so it would
    otherwise carry a previous test's fixture corpus into the next one."""
    dashboard._health_cache.clear()
    yield
    dashboard._health_cache.clear()


class Spy:
    def __init__(self, mode="abstain"):
        self.mode = mode

    def __call__(self, query, top_k=5, **kw):
        if self.mode == "abstain":
            return {"mode": "abstain", "text": "", "confidence": 0.1, "citations": []}
        return {"mode": "retrieval", "text": "court text", "confidence": 0.9,
                "citations": [{"url": "https://courts.delaware.gov/help/x.aspx",
                               "title": "X", "court": "jp", "section": "help"}]}


# --- routes -------------------------------------------------------------------

def test_the_dev_proxy_alias_serves_the_same_routes(client):
    """Vite strips the /api prefix before forwarding, so in development the
    frontend's /api/dashboard/overview arrives here as /dashboard/overview. If
    only one of the two is registered, the dashboard works in exactly one of
    development and production, and the one that breaks is whichever nobody
    checked."""
    assert client.get("/dashboard/overview").status_code == 200
    assert client.get("/api/dashboard/overview").status_code == 200


def test_overview_returns_both_halves(client):
    body = client.get("/api/dashboard/overview").json()
    assert set(body) >= {"questions", "top_unmet", "corpus", "unexplained_terms",
                         "broken_links", "stale_pages", "scope_note"}


def test_overview_states_the_scope_of_its_own_numbers(client):
    """The corpus is one operator's assigned slice, not the whole site. A
    dashboard that says "nothing explains this" without saying "…in the 306
    pages we indexed" is making a claim about Delaware's website that this data
    cannot support."""
    body = client.get("/api/dashboard/overview").json()
    assert "indexed pages" in body["scope_note"]
    assert str(body["corpus"]["pages"]) in body["scope_note"]


def test_term_route_answers_the_prothonotary_question(client):
    body = client.get("/api/dashboard/term", params={"q": "prothonotary"}).json()
    assert body["term"] == "prothonotary"
    assert set(body) >= {"pages_mentioning", "pages_titled", "glossary_entry",
                         "verdict", "sample_pages"}


def test_term_route_rejects_a_too_short_query(client):
    assert client.get("/api/dashboard/term", params={"q": "a"}).status_code == 422


def test_content_health_route_returns_every_panel(client):
    body = client.get("/api/dashboard/health").json()
    assert set(body) >= {"stats", "by_court", "broken_links", "stale_pages",
                         "watchlist_gaps"}


def test_questions_route_reflects_what_was_asked(client, question_log_tmp):
    guarded_answer("what is a prothonotary", client_id="c1",
                   rate_limiter=RateLimiter(max_requests=99, window_seconds=60),
                   answer_fn=Spy("abstain"))
    body = client.get("/api/dashboard/questions").json()
    assert body["summary"]["total"] == 1
    assert body["unmet_demand"][0]["query"] == "what is a prothonotary"
    assert body["notice"] == guard_config.QUESTION_LOG_NOTICE


def test_the_dashboard_never_returns_a_client_identifier(client, question_log_tmp):
    guarded_answer("what is a prothonotary", client_id="user-7f3a-distinctive",
                   rate_limiter=RateLimiter(max_requests=99, window_seconds=60),
                   answer_fn=Spy("abstain"))
    for route in ("/api/dashboard/overview", "/api/dashboard/questions"):
        assert "user-7f3a-distinctive" not in client.get(route).text, route


def test_the_gap_report_route_returns_rows_and_columns(client, monkeypatch, tmp_path):
    path = tmp_path / "gaps.jsonl"
    monkeypatch.setattr(gaps.config, "GAP_LOG_PATH", str(path))
    gaps._seen_events.clear()
    gaps.record(gaps.new_event_id(), "courtroom conduct", "how should I behave",
                "no_supporting_source", "practical", searched_courts=["jp"])
    body = client.get("/api/dashboard/gaps").json()
    assert body["summary"]["total"] == 1
    assert body["rows"][0]["broad_topic"] == "courtroom conduct"
    assert body["columns"] == list(gaps.EXPORT_COLUMNS)


def test_the_gap_export_is_csv_with_the_same_columns(client, monkeypatch, tmp_path):
    path = tmp_path / "gaps.jsonl"
    monkeypatch.setattr(gaps.config, "GAP_LOG_PATH", str(path))
    gaps._seen_events.clear()
    gaps.record(gaps.new_event_id(), "parking", "where do I park",
                "no_supporting_source", "practical")
    res = client.get("/api/dashboard/gaps.csv")
    assert res.status_code == 200
    assert "attachment" in res.headers["content-disposition"]
    assert res.text.splitlines()[0].split(",") == list(gaps.EXPORT_COLUMNS)


def test_a_withheld_gap_never_leaves_through_the_api(client, monkeypatch, tmp_path):
    """15.8 asserted at the boundary, not only in the store."""
    path = tmp_path / "gaps.jsonl"
    monkeypatch.setattr(gaps.config, "GAP_LOG_PATH", str(path))
    gaps._seen_events.clear()
    gaps.record(gaps.new_event_id(), "parking", "parking for my PFA hearing",
                "no_supporting_source", "practical")
    for route in ("/api/dashboard/gaps", "/api/dashboard/gaps.csv",
                  "/api/dashboard/overview"):
        assert "PFA" not in client.get(route).text, route


# --- the token gate -----------------------------------------------------------

def test_routes_are_open_when_no_token_is_configured(client, monkeypatch):
    monkeypatch.setattr(dashboard, "_TOKEN", "")
    assert client.get("/api/dashboard/overview").status_code == 200


def test_a_configured_token_is_required(client, monkeypatch):
    monkeypatch.setattr(dashboard, "_TOKEN", "s3cret")
    assert client.get("/api/dashboard/overview").status_code == 401
    assert client.get("/api/dashboard/overview",
                      headers={"X-Dashboard-Token": "wrong"}).status_code == 401
    assert client.get("/api/dashboard/overview",
                      headers={"X-Dashboard-Token": "s3cret"}).status_code == 200


def test_the_token_gate_covers_every_dashboard_route(client, monkeypatch):
    """Written as a loop over the router's own paths rather than a list, so a
    route added later without a `Depends(require_token)` fails this test instead
    of quietly shipping unauthenticated."""
    monkeypatch.setattr(dashboard, "_TOKEN", "s3cret")
    for prefix in (dashboard.PREFIX, dashboard.DEV_PREFIX):
        for route in dashboard.router.routes:
            path = prefix + route.path
            params = {"q": "prothonotary"} if path.endswith("/term") else {}
            assert client.get(path, params=params).status_code == 401, path


# --- the cache ----------------------------------------------------------------

def test_the_corpus_scan_is_cached_between_calls(client, monkeypatch):
    calls = {"n": 0}
    real = dashboard.audit.content_health

    def counted(*a, **kw):
        calls["n"] += 1
        return real(*a, **kw)

    monkeypatch.setattr(dashboard.audit, "content_health", counted)
    client.get("/api/dashboard/health")
    client.get("/api/dashboard/health")
    client.get("/api/dashboard/overview")
    assert calls["n"] == 1


def test_a_rebuilt_corpus_invalidates_the_cache(client, monkeypatch, tmp_path):
    """A plain TTL would either serve a stale corpus after a rebuild or re-scan
    on a timer for a file that had not changed. The key is the file itself."""
    corpus = tmp_path / "corpus.jsonl"
    corpus.write_text(json.dumps({"page_id": "p1", "url": "u", "title": "T",
                                  "text": "T\n\nbody", "token_estimate": 3}) + "\n")
    monkeypatch.setattr(dashboard, "CORPUS_PATH", str(corpus))

    calls = {"n": 0}
    real = dashboard.audit.content_health

    def counted(*a, **kw):
        calls["n"] += 1
        return real(*a, **kw)

    monkeypatch.setattr(dashboard.audit, "content_health", counted)
    client.get("/api/dashboard/health")
    corpus.write_text(corpus.read_text() + json.dumps(
        {"page_id": "p2", "url": "u2", "title": "T2", "text": "T2\n\nbody",
         "token_estimate": 3}) + "\n")
    client.get("/api/dashboard/health")
    assert calls["n"] == 2


# --- the dashboard must not have broken the API it mounted next to ------------

def test_query_and_health_still_resolve(client, monkeypatch):
    """A router registered after the static mount at "/" would be shadowed;
    registered carelessly it could shadow something else. Cheap to assert, and
    the failure mode is a demo where nothing answers."""
    assert client.get("/health").json()["status"] in {"ok", "degraded"}
    assert client.post("/query", json={"query": "hello"}).status_code == 200
    assert client.post("/api/query", json={"query": "hello"}).status_code == 200
