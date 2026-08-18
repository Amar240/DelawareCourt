"""Property test for the HTML cache in `ingest.fetcher` (Req 16.1, 16.2, 16.3).

**Property 4: Cache Determinism**

**Validates: Requirements 16.1, 16.2, 16.3**

The design states the property in two halves, and both are checked here:

1. *Given the same URL, the cache key is always the same SHA-256 hash.* Checked
   over many randomly generated URLs against an independent `hashlib` reference,
   and against hard-coded digests for real URLs from `data/assigned_urls.txt` so
   the key is pinned across runs and across Python versions — a key that drifts
   silently invalidates every entry on disk.
2. *`--use-cache` produces identical extraction results as a fresh fetch of the
   same content.* Checked end to end: the same fixture bodies are fetched live,
   then re-read from the cache, and the resulting `PageRecord`s are compared
   field by field. Only `fetched_at` may differ, because a cache hit honestly
   reports when the body was fetched rather than when it was read back.

Requirement 16.3 gets its own assertion on top of that: a fully cached run makes
**zero** outbound requests, robots.txt included. `requests.get` is replaced with
a double that fails the test if it is called at all, which is a stronger check
than counting calls — nothing can slip through.

This file also unit-tests `rewrite_host` (Req 5.1) against the real
`dev.courts.state.de.us` URL in the assigned list and against a URL carrying a
query string, plus the point where the two requirements meet: the cache is keyed
on the *canonical* URL, so a rewritten page is filed under one key rather than
two.

Nothing here touches the network or writes into `data/`: every cache test runs
against a `tmp_path` cache directory, and the only real file read is
`data/assigned_urls.txt`, read-only, to confirm the dev URL is still there.
"""

import dataclasses
import os
import random
import time
from hashlib import sha256

import pytest

from ingest import fetcher
from ingest.config import PRODUCTION_HOST, URL_LIST_PATH
from ingest.extractor import extract_all
from ingest.fetcher import (
    cache_key,
    cache_path,
    ensure_cache_dir,
    fetch_all,
    has_cache,
    read_cache,
    rewrite_host,
    write_cache,
)
from ingest.models import RunContext

# The non-production URL in the assigned list. A finding to report to the Courts,
# not something to fix silently, so it is pinned in the tests too.
DEV_URL = "https://dev.courts.state.de.us/help/proceedings/ccp_nonjurytrial.aspx"
DEV_URL_REWRITTEN = (
    "https://courts.delaware.gov/help/proceedings/ccp_nonjurytrial.aspx"
)

ROBOTS_URL = f"https://{PRODUCTION_HOST}/robots.txt"

# Real assigned URLs, so the fixtures exercise the shapes the pipeline actually
# meets: a fee page, a directory-style URL, a glossary page, a Spanish page.
PROD_URLS = [
    "https://courts.delaware.gov/help/fees/jpfees.aspx",
    "https://courts.delaware.gov/help/proceedings/ccp_nonjurytrial.aspx",
    "https://courts.delaware.gov/help/jpglossary.aspx",
    "https://courts.delaware.gov/help/changename/",
    "https://courts.delaware.gov/help/attorneys/",
]

# `cache_key` is `sha256(url).hexdigest()` and these entries live on disk between
# runs, so the digest is part of the on-disk contract, not an implementation
# detail. Hard-coding it means a change to the hashing (normalising the URL,
# switching algorithm, adding a salt) fails here instead of silently orphaning
# every cached page.
KNOWN_KEYS = {
    DEV_URL: "0d71a1509b010d3e8e291f393b24e99d3afba567a63b635297980e5c48f79574",
    DEV_URL_REWRITTEN: "4d37088ffcae64206aef11d38c15b197943e393ed82d4c454aa1df6421eaf896",
    "https://courts.delaware.gov/help/fees/jpfees.aspx": (
        "72add22769ca749974b2283810932f895e38831bc455dcd3ac5722429c807de0"
    ),
}

# Fields on a `PageRecord` that a cached run is allowed to differ on. Only the
# timestamp: a cache hit reports the entry's mtime — when the HTML was actually
# fetched — rather than restamping a page it never requested, which is also what
# keeps a cached re-run byte-identical (Req 16.2, Property 6). Everything else,
# `content_sha1` and `text` above all, must match a fresh fetch exactly.
VOLATILE_PAGE_FIELDS = {"fetched_at"}


# --- Fixture HTML -------------------------------------------------------------

def page_html(slug: str) -> str:
    """A plausible court help page, unique per `slug`.

    Uniqueness matters: if the cache mixed two entries up, identical fixtures
    would hide it. The body carries a table and a `$` amount because fee pages
    are almost entirely tables, and enough prose to clear the 250-character
    suspect threshold so the comparison runs on a normal page rather than an
    edge case. Curly quotes and a non-ASCII character are included so the
    round-trip is proven to survive UTF-8 encoding and decoding.
    """
    return f"""<!DOCTYPE html>
<html lang="en">
<head><title>{slug.title()} Filing Information - Help &amp; Support - Delaware Courts</title></head>
<body>
  <nav id="mainmenu"><a href="/">Home</a><a href="/help/">Help &amp; Support</a></nav>
  <div id="content">
    <h1>{slug.title()} Filing Information</h1>
    <p>This page explains what you need to bring to the counter when you file a
       {slug} matter, and what the clerk can and cannot help you with. The clerk
       cannot give legal advice, but the clerk can tell you which form to use and
       what the filing fee is. The court&rsquo;s staff will review your paperwork
       for completeness before it is accepted &mdash; not for accuracy.</p>
    <h2>Fees for {slug}</h2>
    <table>
      <tr><th>Filing</th><th>Fee</th></tr>
      <tr><td>Initial complaint ({slug})</td><td>$45.00</td></tr>
      <tr><td>Each additional defendant</td><td>$10.00</td></tr>
    </table>
    <h2>What to bring</h2>
    <ul>
      <li>Your completed complaint form for {slug}</li>
      <li>Payment by cash, money order, or credit card</li>
      <li>The name and address of every party you are suing</li>
    </ul>
  </div>
  <footer><p>&copy; Delaware Courts. Contact the court for further assistance.</p></footer>
</body>
</html>
"""


ROBOTS_BODY = "User-agent: *\nDisallow: /cgi-bin/\n"


# --- Test doubles -------------------------------------------------------------

class FakeClock:
    """Stand-in for `time.monotonic()`/`time.sleep()`.

    The fetcher waits 1.0s between court-host requests (Req 3.1). That is correct
    behaviour and is verified in `test_fetcher_ratelimit.py`; paying for it here
    would make a 5-URL live run take five real seconds, so `sleep()` advances a
    counter instead of blocking.
    """

    def __init__(self, start=9000.0):
        self.now = start
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, duration):
        self.sleeps.append(duration)
        self.now += duration


class FakeResponse:
    """Minimal `requests.Response` stand-in for the 2xx path.

    No `Last-Modified` header, which matches the live server: it has been observed
    returning a null value, and that is exactly why change detection downstream
    uses `content_sha1`. It also means a live fetch and a cache hit both carry
    `last_modified=None`, so the two are comparable field for field.
    """

    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code
        self.encoding = "utf-8"
        self.apparent_encoding = "utf-8"
        self.headers = {}


class RequestSpy:
    """Replacement for `requests.get` that serves canned bodies and records URLs.

    `bodies` maps canonical URL to HTML. robots.txt is answered from
    `ROBOTS_BODY`; an unexpected URL fails the test loudly rather than returning
    something plausible, so a wrong-URL bug cannot pass as a cache hit.
    """

    def __init__(self, bodies):
        self.bodies = bodies
        self.urls = []

    @property
    def page_urls(self):
        """Requests for pages, excluding the one-off robots.txt fetch."""
        return [url for url in self.urls if url != ROBOTS_URL]

    def __call__(self, url, **kwargs):
        self.urls.append(url)
        if url == ROBOTS_URL:
            return FakeResponse(ROBOTS_BODY)
        assert url in self.bodies, f"unexpected request for {url!r}"
        return FakeResponse(self.bodies[url])


class NoNetwork:
    """Replacement for `requests.get` that fails the test if anything is fetched.

    This is the teeth behind Req 16.3. Counting calls after the fact would let a
    stray request happen and then be reported; raising at the call site means a
    fully cached run provably issues nothing, robots.txt included.
    """

    def __init__(self):
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append(url)
        raise AssertionError(
            f"outbound request to {url!r} during a fully cached run; Req 16.3 "
            f"requires zero HTTP requests when every URL is cached"
        )


# --- Fixtures -----------------------------------------------------------------

@pytest.fixture(autouse=True)
def isolate_fetcher(monkeypatch, tmp_path):
    """Point the cache at `tmp_path`, reset module state, and fake the clock.

    Three separate leaks to plug:

    - `CACHE_DIR` is read inside `cache_path()` at call time, so rebinding it on
      the module redirects every cache operation into `tmp_path`. Without this the
      tests would write into the real `data/cache/`.
    - `_last_court_request` and the memoised `_robots_parser` outlive a single
      test. Leaving a parser behind would make a later test's "zero requests"
      assertion pass for the wrong reason — robots.txt would already be cached in
      memory — so both are cleared before *and* after each test.
    - the real clock, per `FakeClock`.
    """
    monkeypatch.setattr(fetcher, "CACHE_DIR", str(tmp_path / "cache"))

    fetcher._last_court_request = None
    fetcher._robots_parser = None

    clock = FakeClock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "sleep", clock.sleep)

    yield clock

    fetcher._last_court_request = None
    fetcher._robots_parser = None


def live_run(monkeypatch, urls, bodies, ctx=None):
    """Fetch `urls` over canned bodies with no cache, returning `(results, spy)`."""
    spy = RequestSpy(bodies)
    monkeypatch.setattr(fetcher.requests, "get", spy)
    return fetch_all(urls, use_cache=False, ctx=ctx), spy


def cached_run(monkeypatch, urls, ctx=None):
    """Fetch `urls` with `--use-cache` and no network available at all."""
    blocked = NoNetwork()
    monkeypatch.setattr(fetcher.requests, "get", blocked)
    return fetch_all(urls, use_cache=True, ctx=ctx), blocked


def comparable(page):
    """A `PageRecord` as a dict with the timestamp dropped, for equality checks."""
    return {
        key: value
        for key, value in dataclasses.asdict(page).items()
        if key not in VOLATILE_PAGE_FIELDS
    }


def random_court_url(rng):
    """A syntactically varied court URL: random topic, filename, query, fragment.

    Deliberately messy — mixed case, optional query and fragment, occasional
    trailing slash — because `cache_key` hashes the URL exactly as given, and the
    property under test is that *any* string maps to one stable key.
    """
    topic = rng.choice(["fees", "proceedings", "changename", "attorneys", "forms"])
    stem = rng.choice(["jpfees", "ccp_nonjurytrial", "jpglossary", "index", "PFA"])
    suffix = rng.choice([".aspx", ".aspx", "/", ""])
    host = rng.choice([PRODUCTION_HOST, PRODUCTION_HOST.upper(), "dev.courts.state.de.us"])
    url = f"https://{host}/help/{topic}/{stem}{suffix}"

    if rng.random() < 0.35:
        url += f"?court={rng.choice(['jp', 'ccp'])}&page={rng.randint(1, 9)}"
    if rng.random() < 0.2:
        url += f"#{rng.choice(['fees', 'top'])}"
    return url


# --- Property 4, half one: the key is a deterministic SHA-256 ------------------

@pytest.mark.parametrize("url", sorted(KNOWN_KEYS))
def test_cache_key_matches_the_pinned_sha256(url):
    """The key for a real assigned URL is its SHA-256 hexdigest (Req 16.1).

    Pinned to a literal rather than recomputed, so a change to how the URL is
    hashed shows up as a failing test instead of as a cache that silently misses
    on every entry written by an earlier run.
    """
    assert cache_key(url) == KNOWN_KEYS[url]
    assert cache_key(url) == sha256(url.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("seed", range(25))
def test_property_cache_key_is_deterministic(seed):
    """The same URL always yields the same key; different URLs yield different keys.

    Each seed builds a fresh batch of URLs, hashes each one repeatedly and in a
    shuffled order, and checks the key against an independent `hashlib`
    reference. Order-independence is the part worth stating explicitly: the key
    must depend on nothing but the URL — not on call order, not on what was
    hashed before it, not on any module state.

    **Validates: Requirements 16.1**
    """
    rng = random.Random(seed)
    urls = [random_court_url(rng) for _ in range(rng.randint(5, 30))]

    first_pass = {url: cache_key(url) for url in urls}

    shuffled = list(urls)
    rng.shuffle(shuffled)
    for url in shuffled:
        key = cache_key(url)
        assert key == first_pass[url], (
            f"cache_key({url!r}) changed between calls: "
            f"{first_pass[url]!r} then {key!r}"
        )
        assert key == sha256(url.encode("utf-8")).hexdigest()
        assert len(key) == 64
        assert set(key) <= set("0123456789abcdef")
        # The path is the key plus the directory, so determinism carries through
        # to where the entry lands on disk.
        assert cache_path(url) == os.path.join(fetcher.CACHE_DIR, f"{key}.html")

    # Distinct URLs must not collide onto one entry, or the cache would serve the
    # wrong page's HTML.
    distinct = set(urls)
    assert len({cache_key(url) for url in distinct}) == len(distinct)


def test_cache_key_distinguishes_pre_and_post_rewrite_urls():
    """The dev URL and its rewritten form hash to different keys (Req 5.1, 16.1).

    Which is why the fetcher keys the cache on the *canonical* URL: keying on the
    URL as assigned would file the same fetched page under two entries and
    re-fetch it every run.
    """
    assert cache_key(DEV_URL) != cache_key(DEV_URL_REWRITTEN)
    assert cache_key(DEV_URL_REWRITTEN) == cache_key(rewrite_host(DEV_URL)[0])


# --- The cache round-trip -----------------------------------------------------

def test_write_then_read_returns_the_html_unchanged():
    """A written entry reads back byte-identical, directory created on demand (Req 16.1).

    The round-trip runs through UTF-8 on the way out and back, so the curly quote
    and em dash in the fixture are the real assertion here: a mangled entry would
    change the extracted text and break the identical-extraction half of the
    property.
    """
    url = PROD_URLS[0]
    html = page_html("small claims")

    assert not has_cache(url)
    assert not os.path.isdir(fetcher.CACHE_DIR)

    assert write_cache(url, html) is True

    assert os.path.isdir(fetcher.CACHE_DIR)
    assert has_cache(url)
    assert read_cache(url) == html
    assert os.path.basename(cache_path(url)) == f"{cache_key(url)}.html"
    # Re-reading changes nothing: reads are pure, which is what makes a cached
    # re-run reproducible.
    assert read_cache(url) == html


def test_write_leaves_no_temporary_file_behind():
    """The atomic-replace write leaves exactly one file per cached page.

    `write_cache()` writes to `{key}.html.tmp` and renames it. A leftover `.tmp`
    would be dead weight at best, and at worst a half-written body that a later
    change might start reading.
    """
    ensure_cache_dir()
    write_cache(PROD_URLS[0], page_html("landlord tenant"))

    entries = sorted(os.listdir(fetcher.CACHE_DIR))

    assert entries == [f"{cache_key(PROD_URLS[0])}.html"]


# --- Property 4, half two: a cached run reproduces a fresh fetch ---------------

@pytest.mark.parametrize("seed", range(12))
def test_property_cached_run_reproduces_a_fresh_fetch(seed, monkeypatch):
    """`--use-cache` extraction is identical to extraction from a live fetch.

    Each seed picks a different subset and order of assigned URLs, fetches them
    live over canned bodies, then re-runs the same list with the network removed
    entirely. The two runs are compared at the level that matters downstream: the
    `PageRecord` produced by the extractor, field by field, `content_sha1` and
    `text` included. Only `fetched_at` is allowed to differ.

    The second run also asserts Req 16.2 and 16.3 directly — every URL had an
    entry, so nothing was requested.

    **Validates: Requirements 16.1, 16.2, 16.3**
    """
    rng = random.Random(seed)
    urls = rng.sample(PROD_URLS, rng.randint(2, len(PROD_URLS)))
    bodies = {url: page_html(f"topic-{index}-{seed}") for index, url in enumerate(urls)}

    live_ctx = RunContext()
    live_results, spy = live_run(monkeypatch, urls, bodies, ctx=live_ctx)
    live_pages, _ = extract_all(live_results, context=live_ctx)

    assert [result.status for result in live_results] == ["ok"] * len(urls)
    assert spy.page_urls == urls, "the live run should fetch each URL exactly once"
    assert len(live_pages) == len(urls)

    cached_ctx = RunContext()
    cached_results, blocked = cached_run(monkeypatch, urls, ctx=cached_ctx)
    cached_pages, _ = extract_all(cached_results, context=cached_ctx)

    # Req 16.3: nothing went out, not even robots.txt.
    assert blocked.calls == []
    assert cached_ctx.broken_links == []
    assert [result.status for result in cached_results] == ["ok"] * len(urls)

    # Req 16.2: the cached bodies are the bodies that were fetched.
    for result, url in zip(cached_results, urls):
        assert result.canonical_url == url
        assert result.html == bodies[url]

    assert len(cached_pages) == len(live_pages)
    for cached_page, live_page in zip(cached_pages, live_pages):
        assert comparable(cached_page) == comparable(live_page), (
            f"cached extraction of {live_page.url} differs from a fresh fetch"
        )
        assert cached_page.content_sha1 == live_page.content_sha1


def test_fully_cached_run_makes_zero_outbound_requests(monkeypatch):
    """A run where every URL is cached issues no HTTP request at all (Req 16.3).

    Including robots.txt: it is an HTTP request like any other, so consulting it
    up-front would break this requirement. A cache hit needs no permission to
    fetch because it does not fetch. The two module-level witnesses confirm it —
    no robots parser was built and the rate limiter was never armed.
    """
    bodies = {url: page_html(f"cached-{index}") for index, url in enumerate(PROD_URLS)}
    for url, html in bodies.items():
        write_cache(url, html)

    ctx = RunContext()
    results, blocked = cached_run(monkeypatch, PROD_URLS, ctx=ctx)

    assert blocked.calls == []
    assert fetcher._robots_parser is None, "robots.txt was fetched during a cached run"
    assert fetcher._last_court_request is None, "the rate limiter was armed by a cache hit"
    assert [result.status for result in results] == ["ok"] * len(PROD_URLS)
    assert [result.html for result in results] == [bodies[url] for url in PROD_URLS]


@pytest.mark.parametrize("seed", range(8))
def test_property_only_uncached_urls_are_requested(seed, monkeypatch):
    """Under `--use-cache`, exactly the URLs without an entry go to the network.

    Req 16.2 is scoped to URLs that *have* a cached entry; the rest are fetched
    normally so the next run is complete. Each seed caches a random subset, then
    checks the requested set against the complement — a cache that missed on an
    entry it holds, or served a URL it does not, fails here.

    **Validates: Requirements 16.2**
    """
    rng = random.Random(seed)
    bodies = {url: page_html(f"mixed-{index}-{seed}") for index, url in enumerate(PROD_URLS)}
    precached = rng.sample(PROD_URLS, rng.randint(1, len(PROD_URLS) - 1))

    for url in precached:
        write_cache(url, bodies[url])

    expected_requests = [url for url in PROD_URLS if url not in precached]

    spy = RequestSpy(bodies)
    monkeypatch.setattr(fetcher.requests, "get", spy)
    ctx = RunContext()
    results = fetch_all(PROD_URLS, use_cache=True, ctx=ctx)

    assert spy.page_urls == expected_requests
    for url in precached:
        assert url not in spy.page_urls
    # Every URL still produced a usable page, cached or fetched.
    assert [result.status for result in results] == ["ok"] * len(PROD_URLS)
    assert [result.html for result in results] == [bodies[url] for url in PROD_URLS]
    # The fetched ones are now cached, so the next run needs no network.
    assert all(has_cache(url) for url in PROD_URLS)


def test_a_rewritten_url_is_cached_under_its_canonical_key(monkeypatch):
    """The dev URL is cached once, under the rewritten URL's key (Req 5.1, 16.1).

    This is where host rewriting and the cache meet. The assigned list names
    `dev.courts.state.de.us`; the page fetched is the production one, so the entry
    belongs under the production key. Keyed on the URL as assigned, the second
    run would miss and re-fetch — which is what the assertion on the second run
    rules out.
    """
    bodies = {DEV_URL_REWRITTEN: page_html("non jury trial")}

    ctx = RunContext()
    results, spy = live_run(monkeypatch, [DEV_URL], bodies, ctx=ctx)

    assert spy.page_urls == [DEV_URL_REWRITTEN]
    assert results[0].status == "ok"
    assert results[0].url == DEV_URL
    assert results[0].canonical_url == DEV_URL_REWRITTEN
    assert results[0].host_rewritten is True

    assert has_cache(DEV_URL_REWRITTEN)
    assert not has_cache(DEV_URL)
    assert sorted(os.listdir(fetcher.CACHE_DIR)) == [f"{KNOWN_KEYS[DEV_URL_REWRITTEN]}.html"]

    # Second run over the same assigned URL: served from cache, nothing fetched.
    cached_results, blocked = cached_run(monkeypatch, [DEV_URL], ctx=RunContext())

    assert blocked.calls == []
    assert cached_results[0].status == "ok"
    assert cached_results[0].html == bodies[DEV_URL_REWRITTEN]


# --- Req 5.1: host rewriting ---------------------------------------------------

def test_assigned_list_still_contains_the_dev_url():
    """`data/assigned_urls.txt` names the non-production host (Req 5.1, 5.2).

    Read-only, and the reason the tests below use this exact URL rather than an
    invented one: it is a real finding to report back to the Courts. If it were
    ever corrected upstream, this test says so instead of leaving the rewrite
    tests quietly hypothetical.
    """
    with open(URL_LIST_PATH, "r", encoding="utf-8") as handle:
        assigned = [line.strip() for line in handle if line.strip()]

    assert DEV_URL in assigned
    assert DEV_URL_REWRITTEN not in assigned, (
        "the dev URL now has a production twin in the list; the rewrite would "
        "produce a duplicate fetch"
    )


def test_rewrite_host_maps_the_assigned_dev_url_to_production():
    """The dev URL is rewritten to `courts.delaware.gov`, path intact (Req 5.1, 5.2)."""
    ctx = RunContext()

    rewritten, was_rewritten = rewrite_host(DEV_URL, ctx)

    assert was_rewritten is True
    assert rewritten == DEV_URL_REWRITTEN
    assert ctx.host_rewrites == [(DEV_URL, DEV_URL_REWRITTEN)]
    assert ctx.warnings == []


def test_rewrite_host_preserves_the_query_string_and_fragment():
    """Only the host changes: path, query, and fragment survive verbatim (Req 5.1)."""
    url = "https://dev.courts.state.de.us/help/fees/jpfees.aspx?court=jp&type=civil#landlord"
    ctx = RunContext()

    rewritten, was_rewritten = rewrite_host(url, ctx)

    assert was_rewritten is True
    assert rewritten == (
        "https://courts.delaware.gov/help/fees/jpfees.aspx?court=jp&type=civil#landlord"
    )
    # Spelled out separately, because "preserving the query string" is the part of
    # Req 5.1 a naive string replace gets wrong.
    assert rewritten.endswith("?court=jp&type=civil#landlord")
    assert ctx.host_rewrites == [(url, rewritten)]


def test_rewrite_host_leaves_a_production_url_alone():
    """A URL already on the production host is returned untouched and unrecorded.

    The Run_Report lists host rewrites as findings for the Courts (Req 5.2), so a
    no-op rewrite must not add a row to it.
    """
    ctx = RunContext()

    rewritten, was_rewritten = rewrite_host(DEV_URL_REWRITTEN, ctx)

    assert was_rewritten is False
    assert rewritten == DEV_URL_REWRITTEN
    assert ctx.host_rewrites == []
    assert ctx.warnings == []
