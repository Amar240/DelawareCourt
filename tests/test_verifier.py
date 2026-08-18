"""Unit tests for the post-ingestion spot check in `ingest.verifier` (Req 20.1-20.4).

The verifier is the only phase whose output is aimed at a human: it samples
chunks out of `corpus.jsonl`, re-requests each citation, and prints the chunk
text next to its citation so an operator can judge grounding by eye. What is
pinned here:

- Req 20.1: sampling takes 5 chunks, or every chunk when fewer than 5 exist —
  `random.sample` raises on the latter, and a spot check that crashes on a small
  smoke-run corpus is worse than one that checks all three chunks it has.
- Req 20.2: a citation passes only on a live HTTP 200. A soft-404 body and a
  body at or under `MIN_LIVE_BODY_CHARS` both fail, because this server answers
  200 with a dead shell (contract §3) and a 512-character body cannot contain
  the text that was cited from it.
- Req 20.3: each sample prints url, title, heading, and the chunk text truncated
  to `TEXT_PREVIEW_CHARS`.
- Req 20.4: one warning line per broken citation, plus a pass/fail summary.

No test touches the network — `requests.get` is replaced with a spy — and the
courtesy rate limiter the verifier shares with the fetcher runs against a fake
clock, so court-host URLs cost no real seconds.
"""

import json
import random
import time

import pytest

from ingest import fetcher, verifier
from ingest.config import SOFT_404_MARKERS
from ingest.verifier import (
    MIN_LIVE_BODY_CHARS,
    TEXT_PREVIEW_CHARS,
    check_citation,
    sample_chunks,
    verify,
)

FEES_URL = "https://courts.delaware.gov/help/fees/jpfees.aspx"
DEAD_URL = "https://courts.delaware.gov/help/proceedings/gone.aspx"

# A live page body: comfortably over MIN_LIVE_BODY_CHARS and carrying none of the
# soft-404 markers. Padded with real fee-table wording rather than filler so the
# body would survive marker matching for the same reason a real page does.
LIVE_BODY = (
    "<html><head><title>Justice of the Peace Court Civil Fees - Delaware Courts"
    "</title></head><body><div id='content'><h1>Civil Fees</h1>"
    "<p>The fees below are effective as of the date shown and are subject to "
    "change. Payment is accepted by cash, money order, or credit card at any "
    "Justice of the Peace Court location during regular business hours.</p>"
    "<table><tr><th>Filing</th><th>Fee</th></tr>"
    "<tr><td>Complaint, debt or damages under $500</td><td>$45.00</td></tr>"
    "<tr><td>Complaint, debt or damages $500 to $15,000</td><td>$75.00</td></tr>"
    "<tr><td>Summons, each additional defendant</td><td>$10.00</td></tr>"
    "<tr><td>Appeal to Court of Common Pleas</td><td>$125.00</td></tr></table>"
    "<h2>Landlord/Tenant Filings</h2><p>A summary possession complaint requires "
    "a filing fee of $45.00 plus the cost of service on each defendant.</p>"
    "</div></body></html>"
)

# A soft-404 as this site actually serves one: HTTP 200, full page furniture,
# with the marker buried in the body.
SOFT_404_BODY = (
    "<html><head><title>Page Not Found - Delaware Courts</title></head>"
    "<body><div id='content'><h1>Sorry</h1>"
    "<p>The page you requested is no longer available on this site.</p>"
    "<p>Perhaps the links below can help you find your way.</p>"
    "<ul><li><a href='/help/'>Help &amp; Support</a></li>"
    "<li><a href='/'>Delaware Courts Home</a></li></ul>"
    "</div></body></html>"
    + "<!-- padding to clear the short-body threshold -->" * 12
)


def test_fixtures_clear_the_short_body_threshold():
    """Fixture self-check.

    Both bodies must be longer than `MIN_LIVE_BODY_CHARS`, otherwise the live
    page would fail for the wrong reason and the soft-404 would fail on length
    instead of on its marker — collapsing the two distinct failure modes Req 20.2
    calls for.
    """
    assert len(LIVE_BODY) > MIN_LIVE_BODY_CHARS
    assert len(SOFT_404_BODY) > MIN_LIVE_BODY_CHARS


# --- Test doubles ------------------------------------------------------------

class FakeClock:
    """Stand-in for `time.monotonic()`/`time.sleep()`.

    The verifier reuses the fetcher's 1.0s courtesy interval, so without this a
    five-sample run would spend five real seconds sleeping. `sleep()` advances
    the fake clock instead of blocking.
    """

    def __init__(self, start=9000.0):
        self.now = start
        self.slept = []

    def monotonic(self):
        return self.now

    def sleep(self, duration):
        self.slept.append(duration)
        self.now += duration


class FakeResponse:
    """Minimal `requests.Response` stand-in.

    `encoding` is preset so `check_citation` takes its normal path rather than
    the apparent-encoding re-decode branch.
    """

    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code
        self.encoding = "utf-8"
        self.apparent_encoding = "utf-8"
        self.headers = {}


class RequestSpy:
    """Replacement for `requests.get` returning a per-URL canned response.

    Records every requested URL so tests can assert how many citations were
    checked — that is how sample size is observed from the outside.
    """

    def __init__(self, responses=None, default=None, error=None):
        self.responses = responses or {}
        self.default = default
        self.error = error
        self.urls = []

    def __call__(self, url, **kwargs):
        self.urls.append(url)
        if self.error is not None:
            raise self.error
        if url in self.responses:
            return self.responses[url]
        if self.default is not None:
            return self.default
        raise AssertionError(f"unexpected URL requested: {url}")


@pytest.fixture(autouse=True)
def isolate_network_and_clock(monkeypatch):
    """Neutralise the real clock and reset the fetcher's shared limiter state.

    `_last_court_request` is module-level and outlives a test, so without the
    reset one test's timestamp would gate the next one's first request.
    """
    fetcher._last_court_request = None
    clock = FakeClock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "sleep", clock.sleep)
    yield clock
    fetcher._last_court_request = None


def chunk(seq=0, url=FEES_URL, text="Filing a small claim costs $45.00.", **overrides):
    """Build a corpus-shaped chunk dict, overridable per field."""
    record = {
        "chunk_id": "9816bc39121d-%03d" % seq,
        "url": url,
        "title": "Justice of the Peace Court Civil Fees",
        "heading": "Landlord/Tenant Filings",
        "text": text,
        "court": "jp",
        "topic": "fees",
        "page_type": "fee_schedule",
        "language": "en",
    }
    record.update(overrides)
    return record


def write_corpus(tmp_path, chunks):
    """Write chunks as JSONL under tmp_path and return the path.

    Verification reads a real file, so the corpus fixture is a real file — but
    never `data/corpus.jsonl`, which belongs to actual runs.
    """
    path = tmp_path / "corpus.jsonl"
    with open(path, "w", encoding="utf-8") as handle:
        for record in chunks:
            handle.write(json.dumps(record) + "\n")
    return str(path)


def patch_get(monkeypatch, spy):
    monkeypatch.setattr(verifier.requests, "get", spy)
    return spy


# --- Req 20.2: check_citation ------------------------------------------------

def test_live_200_page_passes(monkeypatch):
    """A 200 with a real body verifies clean (Req 20.2).

    The baseline: without this, a checker that failed everything would satisfy
    every failure test below.
    """
    spy = patch_get(monkeypatch, RequestSpy({FEES_URL: FakeResponse(LIVE_BODY)}))

    assert check_citation(FEES_URL) is None
    assert spy.urls == [FEES_URL]


def test_soft_404_body_fails_with_the_matched_marker(monkeypatch):
    """A 200 carrying a soft-404 marker fails, naming the marker (Req 20.2).

    The status code is 200, so only body inspection catches this. The reason is
    the marker itself rather than a generic label, so a broken citation can be
    traced to the same evidence the fetcher would have used.
    """
    patch_get(monkeypatch, RequestSpy({DEAD_URL: FakeResponse(SOFT_404_BODY)}))

    reason = check_citation(DEAD_URL)

    assert reason in SOFT_404_MARKERS
    # Failed on the marker, not incidentally on length.
    assert "body too short" not in reason


def test_400_character_body_fails_as_too_short(monkeypatch):
    """A 200 whose body is 400 characters fails (Req 20.2).

    No marker matches this body — it is a bare shell, which is the other way this
    server serves a dead page. The reason reports the observed length so the
    finding is actionable without a re-request.
    """
    prefix = "<html><body><p>"
    suffix = "</p></body></html>"
    body = prefix + "x" * (400 - len(prefix) - len(suffix)) + suffix
    assert len(body) == 400

    patch_get(monkeypatch, RequestSpy({DEAD_URL: FakeResponse(body)}))

    assert check_citation(DEAD_URL) == "body too short (400 chars)"


@pytest.mark.parametrize(
    "length,expect_failure",
    [
        (MIN_LIVE_BODY_CHARS - 1, True),
        (MIN_LIVE_BODY_CHARS, True),
        (MIN_LIVE_BODY_CHARS + 1, False),
    ],
)
def test_short_body_threshold_is_inclusive(length, expect_failure, monkeypatch):
    """The threshold rejects at-or-under, accepts just over (Req 20.2).

    Pins which side of `MIN_LIVE_BODY_CHARS` the boundary falls on, so a future
    `<` would not silently start admitting 512-character shells.
    """
    patch_get(monkeypatch, RequestSpy({DEAD_URL: FakeResponse("z" * length)}))

    reason = check_citation(DEAD_URL)

    if expect_failure:
        assert reason == "body too short (%d chars)" % length
    else:
        assert reason is None


def test_non_200_response_fails_with_its_status(monkeypatch):
    """A hard 404 fails, reporting the code (Req 20.2)."""
    patch_get(monkeypatch, RequestSpy({DEAD_URL: FakeResponse(LIVE_BODY, status_code=404)}))

    assert check_citation(DEAD_URL) == "HTTP 404"


def test_request_exception_fails_rather_than_raising(monkeypatch):
    """A timeout is a finding, not a crash (Req 20.2).

    Verification runs after the artifacts are written, so a network problem here
    must be reported and survived rather than taking the run down with it.
    """
    import requests as requests_module

    patch_get(
        monkeypatch,
        RequestSpy(error=requests_module.Timeout("read timed out")),
    )

    reason = check_citation(DEAD_URL)

    assert reason is not None
    assert reason.startswith("request failed (")


@pytest.mark.parametrize("url", ["", "   ", None])
def test_missing_url_fails_without_a_request(url, monkeypatch):
    """A chunk with no citation fails before any request is made (Req 20.2)."""
    spy = patch_get(monkeypatch, RequestSpy())

    assert check_citation(url) == "empty url"
    assert spy.urls == []


# --- Req 20.1: sampling -------------------------------------------------------

def test_sampling_returns_every_chunk_when_fewer_than_five():
    """Fewer than 5 chunks means check all of them (Req 20.1).

    `random.sample` raises when asked for more than the population holds, so this
    is the branch that keeps a smoke run with three chunks verifiable.
    """
    chunks = [chunk(seq=i) for i in range(3)]

    picked = sample_chunks(chunks, sample_size=5)

    assert len(picked) == 3
    assert [c["chunk_id"] for c in picked] == [c["chunk_id"] for c in chunks]


@pytest.mark.parametrize("available", [1, 4, 5])
def test_sampling_at_and_below_the_sample_size_returns_all(available):
    """At exactly 5, and anywhere below, every chunk is returned (Req 20.1)."""
    chunks = [chunk(seq=i) for i in range(available)]

    picked = sample_chunks(chunks, sample_size=5)

    assert len(picked) == available


def test_sampling_takes_five_distinct_chunks_from_a_larger_corpus():
    """A larger corpus yields exactly 5 distinct chunks (Req 20.1).

    Distinctness matters: sampling with replacement would let one chunk stand in
    for five and quietly narrow the spot check.
    """
    chunks = [chunk(seq=i) for i in range(40)]

    picked = sample_chunks(chunks, sample_size=5)

    assert len(picked) == 5
    assert len({c["chunk_id"] for c in picked}) == 5
    assert all(c in chunks for c in picked)


def test_sampling_an_empty_corpus_or_zero_size_yields_nothing():
    """Degenerate inputs return an empty list rather than raising (Req 20.1)."""
    assert sample_chunks([], sample_size=5) == []
    assert sample_chunks([chunk()], sample_size=0) == []
    assert sample_chunks([chunk()], sample_size=-1) == []


# --- Req 20.1-20.4: verify() end to end --------------------------------------

def test_verify_passes_and_prints_every_citation(tmp_path, monkeypatch, capsys):
    """Three live chunks pass, each printed with its citation (Req 20.1, 20.3).

    Fewer than 5 chunks exist, so all three are checked — one request each, and
    no warning line anywhere.
    """
    chunks = [chunk(seq=i) for i in range(3)]
    corpus = write_corpus(tmp_path, chunks)
    spy = patch_get(monkeypatch, RequestSpy(default=FakeResponse(LIVE_BODY)))

    verify(corpus_path=corpus)

    out = capsys.readouterr().out
    assert len(spy.urls) == 3
    assert "[VERIFY] PASS: all 3 sampled citations resolve." in out
    assert "WARNING" not in out
    for record in chunks:
        assert record["chunk_id"] in out
        assert record["url"] in out
        assert record["title"] in out
        assert record["heading"] in out


def test_verify_prints_the_citation_triple_and_truncates_text(tmp_path, monkeypatch, capsys):
    """Chunk text is printed truncated to 500 characters (Req 20.3).

    A fee page chunk runs well past the preview window, so the operator sees the
    head of the text and an explicit truncation marker rather than a wall of
    table rows.
    """
    long_text = "Filing fees are listed below. " * 60
    assert len(long_text) > TEXT_PREVIEW_CHARS
    corpus = write_corpus(tmp_path, [chunk(text=long_text)])
    patch_get(monkeypatch, RequestSpy(default=FakeResponse(LIVE_BODY)))

    verify(corpus_path=corpus)

    out = capsys.readouterr().out
    assert long_text[:TEXT_PREVIEW_CHARS] in out
    assert long_text not in out
    assert "truncated" in out
    assert "url:" in out and "title:" in out and "heading:" in out
    assert "[VERIFY] PASS: the 1 sampled citation resolves." in out


def test_verify_warns_per_broken_citation_and_fails_the_summary(tmp_path, monkeypatch, capsys):
    """A soft-404 and a short body each produce a warning; the summary fails (Req 20.2, 20.4).

    Two of three citations are broken in different ways, so the count in the
    summary and the per-citation warnings both have to be right — a single
    aggregate line would hide which chunk is ungrounded.
    """
    short_url = "https://courts.delaware.gov/help/proceedings/shell.aspx"
    chunks = [
        chunk(seq=0, url=FEES_URL),
        chunk(seq=1, url=DEAD_URL),
        chunk(seq=2, url=short_url),
    ]
    corpus = write_corpus(tmp_path, chunks)
    patch_get(
        monkeypatch,
        RequestSpy(
            {
                FEES_URL: FakeResponse(LIVE_BODY),
                DEAD_URL: FakeResponse(SOFT_404_BODY),
                short_url: FakeResponse("z" * 400),
            }
        ),
    )

    verify(corpus_path=corpus)

    out = capsys.readouterr().out
    warnings = [line for line in out.splitlines() if line.startswith("WARNING [VERIFY]:")]

    assert len(warnings) == 2
    assert any(DEAD_URL in line and "broken citation" in line for line in warnings)
    assert any(short_url in line and "body too short (400 chars)" in line for line in warnings)
    # The live citation is not warned about.
    assert not any("9816bc39121d-000" in line for line in warnings)
    assert (
        "[VERIFY] FAIL: 2 of 3 sampled citations could not be verified (1 passed)."
        in out
    )


def test_verify_samples_five_from_a_larger_corpus(tmp_path, monkeypatch, capsys):
    """A 20-chunk corpus produces exactly 5 requests (Req 20.1).

    Sampling is observed from the outside here: whatever the shuffle picks, the
    verifier must make one request per sampled chunk and no more, because these
    are live requests to a government server.
    """
    corpus = write_corpus(
        tmp_path,
        [
            chunk(seq=i, url="https://courts.delaware.gov/help/topics/p%02d.aspx" % i)
            for i in range(20)
        ],
    )
    spy = patch_get(monkeypatch, RequestSpy(default=FakeResponse(LIVE_BODY)))
    random.seed(402)

    verify(corpus_path=corpus)

    out = capsys.readouterr().out
    assert len(spy.urls) == 5
    assert len(set(spy.urls)) == 5
    assert "Spot-checking 5 of 20 chunks" in out
    assert "[VERIFY] PASS: all 5 sampled citations resolve." in out


def test_verify_skips_a_missing_corpus_without_requests(tmp_path, monkeypatch, capsys):
    """An absent corpus prints a skip notice and makes no requests.

    An empty corpus is a failure the earlier phases and the Run_Report already
    own; re-failing it here would only obscure them.
    """
    spy = patch_get(monkeypatch, RequestSpy())
    missing = str(tmp_path / "corpus.jsonl")

    verify(corpus_path=missing)

    out = capsys.readouterr().out
    assert "verification skipped" in out
    assert spy.urls == []
