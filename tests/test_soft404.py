"""Unit tests for soft-404 detection in `ingest.fetcher` (Req 6.1, 6.2).

This server answers HTTP 200 with a "no longer available" body for pages that no
longer exist (contract §3), so the status code alone cannot be trusted. Two
behaviours are pinned here:

- Req 6.1: `is_soft_404()` recognises each of the three contract markers,
  case-insensitively, and returns the marker that matched so
  `broken_links.csv` can name it. An empty body is also a failure.
- Req 6.2: a soft-404 detected during `fetch_with_retry()` comes back with
  `status="soft_404"` and `html=None`, so the body is dropped at the point of
  detection and can never be handed to the extractor.

Nothing here touches the network: `requests.get` is replaced with a fake, and the
courtesy rate limiter runs against a fake clock so the suite stays fast.
"""

import time

import pytest

from ingest import fetcher
from ingest.config import SOFT_404_MARKERS
from ingest.fetcher import EMPTY_CONTENT_REASON, fetch_with_retry, is_soft_404
from ingest.models import RunContext

COURT_URL = "https://courts.delaware.gov/help/proceedings/smallclaims.aspx"

# Bodies wrapping each marker in the surrounding page furniture a real soft-404
# carries, so the test proves substring matching against a whole document rather
# than an exact-match against a bare marker string.
MARKER_BODIES = {
    "no longer available": """
        <html><head><title>Page Not Found - Delaware Courts</title></head>
        <body><div id="content"><h1>Sorry</h1>
        <p>The page you requested is no longer available on this site.</p>
        </div></body></html>
    """,
    "the page you're looking for cannot be found": """
        <html><head><title>Not Found - Delaware Courts</title></head>
        <body><div id="content">
        <p>We are sorry, the page you're looking for cannot be found.</p>
        </div></body></html>
    """,
    "perhaps the links below can help you find your way": """
        <html><head><title>Delaware Courts</title></head>
        <body><div id="content">
        <p>Perhaps the links below can help you find your way.</p>
        <ul><li><a href="/help/">Help &amp; Support</a></li></ul>
        </div></body></html>
    """,
}

# A real fee page: the highest-stakes false positive in the corpus. Fee pages are
# almost entirely tables of dollar amounts, and wrongly classifying one as dead
# would silently drop the answers to the Courts' highest-volume fee queries.
FEE_PAGE_HTML = """
<html>
<head><title>Justice of the Peace Court Civil Fees - Help &amp; Support - Delaware Courts</title></head>
<body>
  <nav id="mainmenu"><a href="/">Home</a><a href="/help/">Help &amp; Support</a></nav>
  <div id="content">
    <h1>Justice of the Peace Court Civil Fees</h1>
    <p>The fees below are effective as of the date shown and are subject to change.
       Payment is available by cash, money order, or credit card.</p>
    <table>
      <tr><th>Filing</th><th>Fee</th></tr>
      <tr><td>Complaint, debt or damages under $500</td><td>$45.00</td></tr>
      <tr><td>Complaint, debt or damages $500 to $15,000</td><td>$75.00</td></tr>
      <tr><td>Summons, each additional defendant</td><td>$10.00</td></tr>
      <tr><td>Appeal to Court of Common Pleas</td><td>$125.00</td></tr>
    </table>
    <h2>Landlord/Tenant Filings</h2>
    <p>A summary possession complaint requires a filing fee of $45.00 plus service costs.</p>
  </div>
  <footer><p>&copy; Delaware Courts. Contact us for further assistance.</p></footer>
</body>
</html>
"""


# --- Test doubles ------------------------------------------------------------

class FakeClock:
    """Stand-in for `time.monotonic()`/`time.sleep()` so the 1.0s courtesy limit
    between requests costs no real time. `sleep()` advances the clock instead of
    blocking.
    """

    def __init__(self, start=5000.0):
        self.now = start

    def monotonic(self):
        return self.now

    def sleep(self, duration):
        self.now += duration


class FakeResponse:
    """Minimal `requests.Response` stand-in for the 2xx body-classification path.

    `encoding` is preset so `_classify_body` takes its normal path rather than
    the re-decode branch, which is a separate concern from marker matching.
    """

    def __init__(self, text, status_code=200, last_modified=None):
        self.text = text
        self.status_code = status_code
        self.encoding = "utf-8"
        self.apparent_encoding = "utf-8"
        self.headers = {}
        if last_modified is not None:
            self.headers["Last-Modified"] = last_modified


class RequestSpy:
    """Replacement for `requests.get` that returns a canned body and counts calls."""

    def __init__(self, response):
        self.response = response
        self.urls = []

    def __call__(self, url, **kwargs):
        self.urls.append(url)
        return self.response


@pytest.fixture(autouse=True)
def isolate_fetcher(monkeypatch):
    """Reset the fetcher's module-level state and neutralise the real clock.

    `_last_court_request` outlives a single test, so without the reset a later
    test would wait on an earlier test's timestamp.
    """
    fetcher._last_court_request = None
    fetcher._robots_parser = None
    clock = FakeClock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "sleep", clock.sleep)
    yield
    fetcher._last_court_request = None
    fetcher._robots_parser = None


def fetch(monkeypatch, body, url=COURT_URL, ctx=None):
    """Drive `fetch_with_retry` over a canned body with no network access."""
    spy = RequestSpy(FakeResponse(body))
    monkeypatch.setattr(fetcher.requests, "get", spy)
    return fetch_with_retry(url, ctx=ctx), spy


# --- Req 6.1: marker detection ------------------------------------------------

def test_config_carries_the_three_contract_markers():
    """Guard the fixture set against config drift.

    Every test below is parametrized over `SOFT_404_MARKERS`, so if a marker were
    added to config without a body fixture the parametrized tests would silently
    stop covering it. This is what makes "each of the three markers" hold.
    """
    assert len(SOFT_404_MARKERS) == 3
    assert set(SOFT_404_MARKERS) == set(MARKER_BODIES)


@pytest.mark.parametrize("marker", SOFT_404_MARKERS)
def test_each_marker_is_detected_independently(marker):
    """Each contract marker triggers detection on its own (Req 6.1).

    Each body contains exactly one marker, so a pass proves that marker is
    matched rather than being carried by another one in the same document.
    """
    body = MARKER_BODIES[marker]

    assert is_soft_404(body) == marker


@pytest.mark.parametrize("marker", SOFT_404_MARKERS)
def test_detection_is_case_insensitive(marker):
    """Matching ignores case, so the site's own capitalisation cannot evade it (Req 6.1).

    The live pages render these strings sentence-cased or title-cased depending
    on the template, so upper, lower, and title case must all match.
    """
    body = MARKER_BODIES[marker]

    assert is_soft_404(body.upper()) == marker
    assert is_soft_404(body.lower()) == marker
    assert is_soft_404(body.title()) == marker


def test_mixed_casing_within_the_marker_is_detected():
    """A marker whose own letters are mixed-cased still matches (Req 6.1)."""
    body = "<html><body><p>This Page Is No LONGER AvAiLaBlE.</p></body></html>"

    assert is_soft_404(body) == "no longer available"


def test_first_marker_in_config_order_is_returned():
    """A body matching several markers reports the first in config order (Req 6.3).

    Real soft-404s from this site carry both the "cannot be found" line and the
    "links below" line. The returned reason must be deterministic so
    `broken_links.csv` is stable across runs, and it is keyed to config order,
    not to position within the body.
    """
    # "links below" appears first in the body, "cannot be found" first in config.
    body = (
        "<html><body>"
        "<p>Perhaps the links below can help you find your way.</p>"
        "<p>The page you're looking for cannot be found.</p>"
        "</body></html>"
    )

    reason = is_soft_404(body)

    assert reason == "the page you're looking for cannot be found"
    assert SOFT_404_MARKERS.index(reason) == 1


# --- Req 6.1: empty bodies ----------------------------------------------------

@pytest.mark.parametrize("body", ["", "   ", "\n\t  \r\n", None])
def test_empty_body_fails_detection_as_empty_content(body):
    """An empty, whitespace-only, or absent body is a failure, not a page (Req 6.1).

    Nothing is there to index either way, so it fails with `empty_content` rather
    than passing through as a zero-character page. `None` is accepted so callers
    need not pre-check.
    """
    assert is_soft_404(body) == EMPTY_CONTENT_REASON
    assert EMPTY_CONTENT_REASON not in SOFT_404_MARKERS


# --- Req 6.1: the false-positive guard ----------------------------------------

def test_known_good_fee_page_is_not_flagged():
    """A real fee page must pass detection untouched (Req 6.1).

    The consequence of a false positive here is worse than a missed soft-404: the
    page is excluded from the corpus and the assistant loses the fee answers
    entirely, with only a `broken_links.csv` row to explain it.
    """
    assert is_soft_404(FEE_PAGE_HTML) is None


@pytest.mark.parametrize(
    "body",
    [
        "<p>Payment by credit card is available in all JP Courts.</p>",
        "<p>Forms are found in the Forms section of this site.</p>",
        "<p>Below you can help yourself to the self-help resources.</p>",
        "<p>This form is no longer accepted; use the current version.</p>",
    ],
)
def test_wording_near_a_marker_does_not_match(body):
    """Real phrasing that shares words with a marker is not a match (Req 6.1).

    Detection is a whole-phrase substring test, so "available", "found",
    "below can help", and even "no longer accepted" on a live page must not
    strip it from the corpus.
    """
    assert is_soft_404(body) is None


# --- Req 6.2: the extractor never sees a soft-404 body ------------------------

@pytest.mark.parametrize("marker", SOFT_404_MARKERS)
def test_fetch_marks_soft_404_and_drops_the_body(marker, monkeypatch):
    """A soft-404 returns `status="soft_404"` with `html=None` (Req 6.2).

    Dropping the body at the point of detection is what guarantees exclusion:
    the extractor cannot process a page whose HTML is gone, so no later caller
    has to remember to check the status first.
    """
    ctx = RunContext()

    result, spy = fetch(monkeypatch, MARKER_BODIES[marker], ctx=ctx)

    assert result.status == "soft_404"
    assert result.html is None
    assert result.failure_reason == marker
    # The 200 is preserved: the reason this page is dead is the body, not the code.
    assert result.http_status == 200
    assert result.canonical_url == COURT_URL
    # Settled answer, so no retries were spent on it.
    assert len(spy.urls) == 1
    assert any(marker in warning for warning in ctx.warnings)


def test_fetch_marks_an_empty_body_as_soft_404(monkeypatch):
    """A 200 with an empty body is excluded too, with reason `empty_content` (Req 6.2)."""
    result, _ = fetch(monkeypatch, "   \n  ")

    assert result.status == "soft_404"
    assert result.html is None
    assert result.failure_reason == EMPTY_CONTENT_REASON


def test_fetch_keeps_the_body_of_a_real_page(monkeypatch):
    """The complement of Req 6.2: a live page comes back `ok` with its HTML intact.

    Without this, a detector that flagged everything would pass every test above.
    """
    ctx = RunContext()

    result, _ = fetch(monkeypatch, FEE_PAGE_HTML, ctx=ctx)

    assert result.status == "ok"
    assert result.html == FEE_PAGE_HTML
    assert result.failure_reason is None
    assert "$45.00" in result.html
    assert ctx.warnings == []
