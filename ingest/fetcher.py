"""Network and cache layer: load URLs, rewrite hosts, check robots.txt, rate limit, retry, detect soft-404s, read/write the HTML cache."""

from __future__ import annotations

import os
import sys
import threading
import time
from datetime import datetime, timezone
from hashlib import sha256
from collections.abc import Iterable
from urllib.parse import urljoin, urlparse, urlunparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

from .config import (
    BACKOFF_BASE,
    CACHE_DIR,
    FETCH_TIMEOUT,
    MAX_RETRIES,
    PRODUCTION_HOST,
    RATE_LIMIT_SECONDS,
    SOFT_404_MARKERS,
    URL_LIST_PATH,
    USER_AGENT,
)
from .models import FetchResult, RunContext

_COMMENT_PREFIX = "#"

# Sent on every request to the court web server, robots.txt included, so the
# Courts' logs can identify this pipeline and reach a human (Req 2.3).
_HEADERS = {"User-Agent": USER_AGENT}

_ROBOTS_URL = f"https://{PRODUCTION_HOST}/robots.txt"

# robots.txt is fetched once per process and reused for every URL check (Req 2.1).
_robots_parser: RobotFileParser | None = None

# Monotonic timestamp of the last request to the court host, or None before the
# first one. Monotonic rather than wall-clock so an NTP step cannot make the
# elapsed interval look longer than it was (Req 3.1).
_last_court_request: float | None = None
_rate_limit_lock = threading.Lock()


def _fatal(message: str) -> None:
    """Print a descriptive message to stderr and exit non-zero.

    Used only for the fatal errors this module owns (Req 1.2). Per-URL problems
    are recorded in `RunContext` and never terminate the run.
    """
    print(f"FATAL [fetch]: {message}", file=sys.stderr)
    raise SystemExit(1)


def load_urls(path: str = URL_LIST_PATH) -> list[str]:
    """Read the assigned URL list, one URL per line.

    Blank lines and whole-line comments (leading `#`) are dropped. A `#` inside a
    line is left alone because it is a legitimate URL fragment delimiter, so only
    lines that *start* with `#` count as comments.

    A missing, unreadable, or effectively empty file is fatal (Req 1.2): the run
    has no input and continuing would produce a silently empty corpus.

    Only the URLs in this file are processed — nothing here crawls or discovers
    (Req 1.1, 1.3). Discovery is a separate reporting-only path.
    """
    if not os.path.isfile(path):
        _fatal(
            f"URL list not found at {path!r}. The pipeline has no input; "
            f"create the file with one URL per line and re-run."
        )

    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError as exc:
        _fatal(f"URL list at {path!r} could not be read: {exc}")

    urls = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith(_COMMENT_PREFIX):
            continue
        urls.append(stripped)

    if not urls:
        _fatal(
            f"URL list at {path!r} contains no URLs (only blank lines or "
            f"comments). Nothing to fetch."
        )

    return urls


def rewrite_host(url: str, ctx: RunContext | None = None) -> tuple[str, bool]:
    """Rewrite a non-production host to `courts.delaware.gov`.

    Returns `(url, was_rewritten)`. Scheme, path, query, and fragment are
    preserved verbatim; only the host is replaced (Req 5.1). Every rewrite is
    recorded on `ctx.host_rewrites` as `(original, rewritten)` so the Run_Report
    can name it (Req 5.2) — the `dev.courts.state.de.us` URL in the assigned list
    is a finding for the Courts, not something to fix silently.

    Parsing or reconstruction failure is recoverable (Req 5.3): the original URL
    is returned unchanged and a warning lands on `ctx.warnings`.
    """
    try:
        parts = urlparse(url)
        host = parts.netloc

        if not host:
            _warn(
                ctx,
                f"Host rewrite skipped for {url!r}: no host found in the URL. "
                f"Using the URL as given.",
            )
            return url, False

        # Compare on the hostname only, so a port or userinfo does not defeat the
        # match, and case-insensitively since hosts are not case-sensitive.
        hostname = (parts.hostname or "").lower()
        if hostname == PRODUCTION_HOST:
            return url, False

        rewritten = urlunparse(parts._replace(netloc=PRODUCTION_HOST))
    except (ValueError, TypeError) as exc:
        _warn(
            ctx,
            f"Host rewrite failed for {url!r} ({exc}). Using the original "
            f"non-production URL.",
        )
        return url, False

    if ctx is not None:
        ctx.host_rewrites.append((url, rewritten))

    return rewritten, True


def _warn(ctx: RunContext | None, message: str) -> None:
    """Record a recoverable problem for the Run_Report, or echo it if no context."""
    if ctx is not None:
        ctx.warnings.append(message)
    else:
        print(f"WARNING [fetch]: {message}", file=sys.stderr)


# --- robots.txt --------------------------------------------------------------

def init_robots_parser(ctx: RunContext | None = None) -> RobotFileParser:
    """Download and parse `https://courts.delaware.gov/robots.txt` once (Req 2.1).

    The parsed result is memoised at module level, so calling this again returns
    the same parser without a second request — 60 URLs must not mean 60
    robots.txt fetches. The download itself goes through `_enforce_rate_limit()`
    because it is an HTTP request to the court host like any other (Req 3.1).

    `requests` is used instead of `RobotFileParser.read()` so the fetch carries
    the `UD-Hennovate-Team402/1.0` User-Agent (Req 2.3); `RobotFileParser.read()`
    would send the default urllib agent, which some servers reject outright.

    A robots.txt that cannot be retrieved (network error, 4xx, 5xx) yields an
    empty rule set, which allows every URL, and a warning in the Run_Report.
    Failing open is the deliberate choice here: the alternative is that one
    unreachable file silently drops all 60 assigned pages from the corpus, and
    the assigned list is a small, human-curated set of public self-help pages.
    The warning makes the situation visible rather than assumed.
    """
    global _robots_parser

    if _robots_parser is not None:
        return _robots_parser

    parser = RobotFileParser()
    parser.set_url(_ROBOTS_URL)

    lines: list[str] = []
    _enforce_rate_limit(_ROBOTS_URL)
    try:
        response = requests.get(_ROBOTS_URL, headers=_HEADERS, timeout=FETCH_TIMEOUT)
    except requests.RequestException as exc:
        _warn(
            ctx,
            f"robots.txt at {_ROBOTS_URL} could not be fetched ({exc}). "
            f"Proceeding with no robots restrictions.",
        )
    else:
        if response.status_code == 200:
            lines = response.text.splitlines()
        else:
            _warn(
                ctx,
                f"robots.txt at {_ROBOTS_URL} returned HTTP "
                f"{response.status_code}. Proceeding with no robots restrictions.",
            )

    # parse() also stamps the parser as read; without it `can_fetch` returns
    # False for everything, which would look like a site-wide disallow.
    parser.parse(lines)

    _robots_parser = parser
    return parser


def check_robots(url: str, ctx: RunContext | None = None) -> bool:
    """Return True when `robots.txt` allows this pipeline to fetch `url` (Req 2.2).

    Pass the canonical (post-rewrite) URL: the rules belong to
    `courts.delaware.gov`, so a non-production URL must be rewritten first or the
    check is against the wrong host.

    A False result records the skip on `ctx.warnings` for the Run_Report; the
    caller turns it into a `FetchResult` with `status="robots_blocked"`. Blocked
    URLs are *not* broken links — nothing is wrong with the page, we simply were
    asked not to fetch it — so they stay out of `broken_links.csv` (Req 7.1).
    """
    parser = init_robots_parser(ctx)

    try:
        allowed = parser.can_fetch(USER_AGENT, url)
    except Exception as exc:  # noqa: BLE001 - a parser quirk must not abort the run
        _warn(
            ctx,
            f"robots.txt check failed for {url!r} ({exc}). Treating the URL as "
            f"allowed.",
        )
        return True

    if not allowed:
        _warn(
            ctx,
            f"Skipped {url!r}: disallowed by robots.txt for User-Agent "
            f"{USER_AGENT!r}.",
        )

    return allowed


# --- Courtesy rate limit -----------------------------------------------------

def is_court_host(url: str) -> bool:
    """Return True when `url` points at `courts.delaware.gov`.

    Compares the hostname only, lowercased, so a port or userinfo in the URL
    does not defeat the match. Non-production court hosts are covered because
    `rewrite_host()` maps them onto the production host *before* anything is
    fetched (Req 3.1), so by the time the limiter sees a URL it already names
    this host.

    Anything else — an AWS endpoint above all — is not the court host, which is
    what keeps the courtesy limit off the Bedrock path (Req 3.2).
    """
    try:
        hostname = (urlparse(url).hostname or "").lower()
    except (ValueError, TypeError):
        return False
    return hostname == PRODUCTION_HOST


def _enforce_rate_limit(url: str | None = None) -> None:
    """Block until at least `RATE_LIMIT_SECONDS` has passed since the last request.

    Call this immediately before every HTTP request to the court web server. The
    interval is measured with `time.monotonic()` and re-checked after each sleep,
    because `time.sleep()` may return marginally early; Req 3.1 allows no
    tolerance, so a short sleep is topped up rather than accepted.

    `url` is optional. When given, a URL that is not the court host returns
    immediately without sleeping — the limit is keyed to that one host (Req 3.2).
    When omitted, the caller is asserting it is about to hit the court host.

    This is a courtesy limit for a government web server, not a throttle for AWS.
    The embedder never calls it: Bedrock requests run concurrently with no sleep
    between them (Req 3.2, 15.1).
    """
    global _last_court_request

    if url is not None and not is_court_host(url):
        return

    # Held across the sleep so two callers cannot both decide the wait is over
    # and fire back-to-back. Fetching is single-threaded today; the lock keeps
    # the guarantee true regardless of who calls.
    with _rate_limit_lock:
        if _last_court_request is not None:
            while True:
                remaining = RATE_LIMIT_SECONDS - (time.monotonic() - _last_court_request)
                if remaining <= 0:
                    break
                time.sleep(remaining)

        _last_court_request = time.monotonic()


# --- Soft-404 detection ------------------------------------------------------

# Reason recorded for a 200 response whose body is empty or whitespace only.
# Named separately from the marker strings because nothing matched — the page
# simply carries no content (contract §2 reason enum).
EMPTY_CONTENT_REASON = "empty_content"


def is_soft_404(html_text: str | None) -> str | None:
    """Return the reason this body is a dead page, or None when it looks real.

    This server answers HTTP 200 with a "no longer available" body for missing
    pages (contract §3), so the status code alone cannot be trusted — trusting it
    means indexing ghost pages the assistant will then cite with confidence
    (Req 6.1). Confirmed live on `/help/proceedings/smallclaims.aspx`.

    Matching is a case-insensitive substring test against `SOFT_404_MARKERS`, and
    the *first* marker that matches is returned so `broken_links.csv` can name
    which one fired (Req 6.3). Markers are checked in config order, not by
    position in the body.

    An empty or whitespace-only body returns `EMPTY_CONTENT_REASON` instead of a
    marker: there is nothing to index either way, so it fails detection rather
    than passing through as a zero-character page. `None` is treated the same as
    an empty body so a caller need not pre-check.

    Returns a truthy reason string on failure and None on success, which reads
    oddly as a predicate but lets the caller get the matched marker in one call.
    """
    if html_text is None or not html_text.strip():
        return EMPTY_CONTENT_REASON

    low = html_text.lower()
    for marker in SOFT_404_MARKERS:
        if marker in low:
            return marker

    return None


# --- Fetch with retry --------------------------------------------------------

def _utc_now_iso() -> str:
    """Current UTC time as ISO 8601 to the second, e.g. `2026-08-17T18:49:14+00:00`.

    Second precision and an explicit `+00:00` offset match the timestamp format
    in contract §2, so `broken_links.csv` rows are comparable across the five
    people scraping in parallel (Req 4.2, 6.3, 7.2, 7.3).
    """
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _result(
    canonical_url: str,
    status: str,
    http_status: int | None = None,
    html: str | None = None,
    last_modified: str | None = None,
    original_url: str | None = None,
    failure_reason: str | None = None,
    fetched_at: str | None = None,
) -> FetchResult:
    """Build a `FetchResult`, deriving the rewrite fields from `original_url`.

    `url` is the URL as assigned (the original when a rewrite happened), while
    `canonical_url` is what was actually requested. Keeping both means the
    Run_Report can show the `dev.courts.state.de.us` finding without losing track
    of the page it produced (Req 5.2).

    `fetched_at` defaults to now, which is right for a live request. Cache reads
    pass the time the body was actually fetched instead, so a `--use-cache` run
    does not restamp pages it never requested (Req 16.2).
    """
    rewritten = original_url is not None and original_url != canonical_url
    return FetchResult(
        url=original_url if rewritten else canonical_url,
        canonical_url=canonical_url,
        status=status,
        http_status=http_status,
        html=html,
        last_modified=last_modified,
        fetched_at=fetched_at if fetched_at is not None else _utc_now_iso(),
        host_rewritten=rewritten,
        original_url=original_url if rewritten else None,
        failure_reason=failure_reason,
    )


def fetch_with_retry(
    url: str,
    ctx: RunContext | None = None,
    original_url: str | None = None,
) -> FetchResult:
    """Fetch one page, retrying transient failures, and classify the outcome.

    `url` is the canonical (post-rewrite) URL to request; pass the pre-rewrite URL
    as `original_url` when `rewrite_host()` changed it. Every request carries the
    `UD-Hennovate-Team402/1.0` User-Agent (Req 2.3) and `FETCH_TIMEOUT`.

    Attempts: 1 original + `MAX_RETRIES` (3) retries, so 4 total, sleeping 2s, 4s,
    then 8s between them (Req 4.1). `_enforce_rate_limit()` runs immediately
    before *every* attempt, retries included — a retry is a request to the same
    government server and gets the same courtesy interval (Req 3.1). The backoff
    sleep is on top of that interval, not instead of it.

    Retried: `requests.Timeout` and HTTP 5xx. Also `requests.ConnectionError`,
    which is the same class of transient network fault the retry exists for, and
    which `requests` raises instead of `Timeout` for a dropped connection.

    Never retried: **any 4xx** (contract §6). A 404 or 403 is a settled answer
    from the server, so retrying it only burns the rate limit budget three more
    times for a result that will not change. Other `requests` exceptions
    (`TooManyRedirects`, `InvalidURL`, ...) are equally settled and also fail on
    the first attempt.

    Outcomes, all returned as a `FetchResult` — a per-URL failure is recoverable
    and never raises, so one dead page cannot end a 60-page run:

    - `status="ok"` with the body, for a 2xx whose body has no soft-404 marker
    - `status="soft_404"` for a 2xx whose body is a dead page, with the matched
      marker (or `empty_content`) as `failure_reason` and `html=None` so the page
      can never reach the extractor (Req 6.2)
    - `status="hard_failure"` with reason "hard failure after 3 retries" when all
      4 attempts fail (Req 4.2), or an `http_error:` reason for a non-retryable
      response

    Detail about *what* failed goes to `ctx.warnings` rather than into
    `failure_reason`, because `broken_links.csv` is a deliverable for the Courts'
    web team and its reason column is a fixed vocabulary (contract §2), not a
    place for stack-trace prose.
    """
    attempts = MAX_RETRIES + 1
    last_status: int | None = None
    last_detail = "no attempt was made"

    for attempt in range(attempts):
        # Before every attempt, retries included (Req 3.1).
        _enforce_rate_limit(url)

        try:
            response = requests.get(url, headers=_HEADERS, timeout=FETCH_TIMEOUT)
        except requests.Timeout as exc:
            last_status = None
            last_detail = f"timeout after {FETCH_TIMEOUT}s ({exc})"
        except requests.ConnectionError as exc:
            last_status = None
            last_detail = f"connection error ({exc})"
        except requests.RequestException as exc:
            # Malformed URL, redirect loop, and friends: no retry will fix these.
            return _result(
                url,
                status="hard_failure",
                original_url=original_url,
                failure_reason=f"http_error: request failed ({exc})",
            )
        else:
            code = response.status_code

            if 200 <= code < 300:
                return _classify_body(
                    response, url, ctx=ctx, original_url=original_url
                )

            if 400 <= code < 500:
                # Contract §6: never retry a 4xx.
                _warn(
                    ctx,
                    f"{url!r} returned HTTP {code}; not retried (client error).",
                )
                return _result(
                    url,
                    status="hard_failure",
                    http_status=code,
                    original_url=original_url,
                    failure_reason=f"http_error: HTTP {code}",
                )

            if 500 <= code < 600:
                last_status = code
                last_detail = f"HTTP {code}"
            else:
                # 1xx/3xx surfacing here means redirects were already followed
                # and the server still gave nothing usable.
                return _result(
                    url,
                    status="hard_failure",
                    http_status=code,
                    original_url=original_url,
                    failure_reason=f"http_error: HTTP {code}",
                )

        # Retryable failure. Sleep 2s, 4s, 8s — but not after the final attempt,
        # which would delay the run for a result nobody waits on.
        if attempt < attempts - 1:
            time.sleep(BACKOFF_BASE ** (attempt + 1))

    _warn(
        ctx,
        f"{url!r} failed all {attempts} attempts; last failure: {last_detail}.",
    )
    return _result(
        url,
        status="hard_failure",
        http_status=last_status,
        original_url=original_url,
        failure_reason=f"hard failure after {MAX_RETRIES} retries",
    )


def _classify_body(
    response: requests.Response,
    canonical_url: str,
    ctx: RunContext | None = None,
    original_url: str | None = None,
) -> FetchResult:
    """Turn a 2xx response into an `ok` or `soft_404` result.

    Split out of `fetch_with_retry` so the retry loop stays readable: everything
    here is about the body, not about whether to try again.

    `requests` falls back to ISO-8859-1 when a text response declares no charset,
    which mangles the curly quotes in "the page you're looking for cannot be
    found" and can make a soft-404 marker miss. When no charset is declared, the
    body is re-decoded using the encoding sniffed from its content instead.

    Soft-404 results deliberately carry `html=None`: dropping the body at the
    point of detection is what guarantees it can never be handed to the extractor
    (Req 6.2), rather than relying on every later caller to check the status.
    """
    last_modified = response.headers.get("Last-Modified")

    # This server has been observed returning a null Last-Modified, which is why
    # change detection downstream uses content_sha1 instead.
    if response.encoding is None:
        response.encoding = response.apparent_encoding

    html = response.text
    reason = is_soft_404(html)

    if reason is not None:
        _warn(
            ctx,
            f"{canonical_url!r} returned HTTP {response.status_code} but the body "
            f"is a dead page ({reason}); excluded from the corpus.",
        )
        return _result(
            canonical_url,
            status="soft_404",
            http_status=response.status_code,
            html=None,
            last_modified=last_modified,
            original_url=original_url,
            failure_reason=reason,
        )

    return _result(
        canonical_url,
        status="ok",
        http_status=response.status_code,
        html=html,
        last_modified=last_modified,
        original_url=original_url,
    )


# --- HTML cache --------------------------------------------------------------

# Reason recorded when a cache entry exists but cannot be turned into HTML.
# Req 16.4 makes this page-fatal with no network fallback, so it needs its own
# vocabulary entry in `broken_links.csv` rather than being folded into
# `hard_failure` — the page is not broken, our copy of it is.
CACHE_ERROR_REASON = "cache read failure"

# Suffix for the in-progress file used by `write_cache()`. Never read back.
_CACHE_TMP_SUFFIX = ".tmp"

# A cache hit never touched the network, but the entry only exists because a 2xx
# response produced it (`write_cache()` is called for successful fetches only),
# and `PageRecord.http_status` is a plain int. Recording 200 keeps a cached run's
# corpus rows identical to a live run's instead of leaking a None downstream.
_CACHED_HTTP_STATUS = 200


class CacheReadError(Exception):
    """A cache entry exists but is unusable (unreadable, or not valid UTF-8).

    Raised rather than returned so a corrupt entry cannot be mistaken for a cache
    miss and quietly re-fetched, which is exactly what Req 16.4 forbids.
    """


def cache_key(url: str) -> str:
    """Cache key for a URL: `sha256(url).hexdigest()` (Req 16.1).

    Pass the *canonical* (post-rewrite) URL. The cache stores what was fetched,
    so keying on the pre-rewrite URL would file the same page under two keys.

    The URL is hashed exactly as given — no lowercasing, no trailing-slash or
    query normalisation. Two spellings of the same page therefore get two
    entries, which costs a duplicate fetch at worst; normalising instead risks
    two genuinely different URLs colliding onto one entry, which would serve the
    wrong HTML for a page. Determinism is the property that matters here
    (Property 4): the same string always yields the same key, in this run and in
    every later one.
    """
    return sha256(url.encode("utf-8")).hexdigest()


def cache_path(url: str) -> str:
    """Absolute-or-relative path of the cache entry for `url`: `data/cache/{key}.html`."""
    return os.path.join(CACHE_DIR, f"{cache_key(url)}.html")


def has_cache(url: str) -> bool:
    """Return True when a cache entry file exists for `url`.

    Existence only — readability is not checked here, because an entry that
    exists but cannot be read is page-fatal (Req 16.4), not a miss. Answering
    False for it would send the page to the network, which is the one thing that
    requirement rules out.
    """
    return os.path.isfile(cache_path(url))


def ensure_cache_dir() -> str:
    """Create `data/cache/` if needed and return its path (task 3.4: on demand).

    Called from `write_cache()` rather than at import time so a `--use-cache` run
    against an existing cache, or a run that fetches nothing, does not create
    directories as a side effect of importing this module.
    """
    os.makedirs(CACHE_DIR, exist_ok=True)
    return CACHE_DIR


def write_cache(url: str, html: str, ctx: RunContext | None = None) -> bool:
    """Store `html` as the cache entry for `url`; return True when it landed (Req 16.1).

    Written to a temporary file in the same directory and then `os.replace()`d
    into position, which is atomic on the same filesystem. A run interrupted
    mid-write therefore leaves either the previous entry or no entry — never a
    truncated one that the next `--use-cache` run would have to treat as a
    page-fatal error (Req 16.4).

    A write failure is recoverable, unlike a read failure: the body is already in
    hand and the page continues through the pipeline normally. Only the next
    run's cache hit is lost, so this warns and returns False instead of failing
    the page. Requirement 16.4 is specifically about reading.
    """
    path = cache_path(url)
    tmp_path = f"{path}{_CACHE_TMP_SUFFIX}"

    try:
        ensure_cache_dir()
        with open(tmp_path, "w", encoding="utf-8") as handle:
            handle.write(html)
        os.replace(tmp_path, path)
    except OSError as exc:
        _warn(
            ctx,
            f"Cache write failed for {url!r} at {path!r} ({exc}). The page was "
            f"fetched and is unaffected; the next run will re-fetch it.",
        )
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        return False

    return True


def read_cache(url: str) -> str:
    """Return the cached HTML for `url`, or raise `CacheReadError` (Req 16.2, 16.4).

    Raises `CacheReadError` when the entry is missing, unreadable (permissions,
    I/O error), not valid UTF-8, or empty. An empty entry counts as corrupt
    rather than as an empty page: `write_cache()` only ever stores a non-empty
    body that already passed soft-404 detection, so zero bytes means a truncated
    or failed write, not a page with no content.

    No network fallback happens here or anywhere above (Req 16.4) — the caller
    turns the exception into a `cache_error` result.
    """
    path = cache_path(url)

    try:
        with open(path, "r", encoding="utf-8") as handle:
            html = handle.read()
    except FileNotFoundError as exc:
        raise CacheReadError(f"no cache entry at {path!r}") from exc
    except UnicodeDecodeError as exc:
        raise CacheReadError(f"cache entry at {path!r} is not valid UTF-8: {exc}") from exc
    except OSError as exc:
        raise CacheReadError(f"cache entry at {path!r} could not be read: {exc}") from exc

    if not html:
        raise CacheReadError(f"cache entry at {path!r} is empty (truncated write)")

    return html


def _cached_fetched_at(path: str) -> str:
    """The entry's modification time as an ISO 8601 UTC timestamp.

    A cache hit reports when the HTML was *fetched*, not when it was read back.
    Besides being the honest answer, it is what makes a cached re-run idempotent:
    reads do not touch the file, so `fetched_at` is stable across runs and the
    corpus lines they produce stay byte-identical (Req 21.2, Property 6).

    Falls back to now if the timestamp cannot be read — a stat failure on a file
    we just opened is not worth failing a page over.
    """
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return _utc_now_iso()
    return datetime.fromtimestamp(mtime, timezone.utc).isoformat(timespec="seconds")


def fetch_from_cache(
    url: str,
    ctx: RunContext | None = None,
    original_url: str | None = None,
) -> FetchResult:
    """Build a `FetchResult` from the cache entry for `url` — zero network requests.

    `url` is the canonical (post-rewrite) URL, matching `fetch_with_retry()`.
    Only call this when `has_cache(url)` is True; a missing entry produces a
    `cache_error` here rather than a silent re-fetch, because the decision to use
    the cache belongs to the caller (Req 16.2).

    The cached body still goes through `is_soft_404()`. The cache is a store of
    bytes, not of verdicts: an entry written before a marker was added to
    `SOFT_404_MARKERS`, or a hand-built fixture, must be excluded from the corpus
    on a cached run exactly as it would be on a live one (Req 6.2). As in the
    live path, a soft-404 result carries `html=None` so the body cannot reach the
    extractor.

    `last_modified` is None for every cache hit: the entry stores the HTML body
    only, and this server has been observed returning a null `Last-Modified`
    anyway, so downstream change detection uses `content_sha1` instead.

    Outcomes: `status="ok"`, `status="soft_404"`, or `status="cache_error"` with
    reason `cache read failure` (Req 16.4). Never raises.
    """
    path = cache_path(url)

    try:
        html = read_cache(url)
    except CacheReadError as exc:
        _warn(
            ctx,
            f"Cache read failed for {url!r} ({exc}). The page is skipped and no "
            f"network request is made for it (Req 16.4).",
        )
        return _result(
            url,
            status="cache_error",
            original_url=original_url,
            failure_reason=CACHE_ERROR_REASON,
        )

    fetched_at = _cached_fetched_at(path)
    reason = is_soft_404(html)

    if reason is not None:
        _warn(
            ctx,
            f"Cached copy of {url!r} is a dead page ({reason}); excluded from the "
            f"corpus.",
        )
        return _result(
            url,
            status="soft_404",
            http_status=_CACHED_HTTP_STATUS,
            html=None,
            original_url=original_url,
            failure_reason=reason,
            fetched_at=fetched_at,
        )

    return _result(
        url,
        status="ok",
        http_status=_CACHED_HTTP_STATUS,
        html=html,
        original_url=original_url,
        fetched_at=fetched_at,
    )


# --- Reporting-only link discovery -------------------------------------------

# Only links under this path count. The corpus is the Courts' self-help content
# and `/help/` is where it lives, so a link to the case-search app or the home
# page is not a coverage gap (Req 24.1). Compared case-insensitively: this server
# treats paths case-insensitively and the assigned list is not uniformly cased.
_HELP_PATH_PREFIX = "/help/"

# Schemes worth reporting. `mailto:`, `tel:`, and `javascript:` hrefs are not
# pages, and `urljoin()` passes them through intact rather than resolving them
# away, so they have to be rejected here.
_DISCOVERY_SCHEMES = frozenset({"http", "https"})

# Suffixes that are not HTML pages. Req 24.4 is the whole point of reporting a
# link — an operator pastes it into the URL_List and the next run picks it up —
# and a PDF form or a stylesheet fed through the extractor produces a garbage
# page record rather than content. Filtering them here keeps the reported list
# actionable instead of making the operator triage it by eye.
_NON_PAGE_SUFFIXES = (
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip",
    ".jpg", ".jpeg", ".png", ".gif", ".svg", ".ico", ".css", ".js", ".xml",
)


def _discovery_key(url: str) -> str:
    """Comparison key that treats two spellings of the same page as one URL.

    Used only to answer "have we already got this one?" — the reported URL is
    always the link as it appeared on the page, never this key.

    Normalises three ways a link can differ from the assigned URL while naming
    the same page: the fragment is dropped, the path is lowercased (this server
    is case-insensitive), and the host is mapped onto the production host. That
    last one matters concretely — the assigned list contains a
    `dev.courts.state.de.us` URL, and without it the production link every real
    page uses would be reported as a "new" discovery of a page already fetched
    (Req 5.1, 24.1).

    Mapping *any* host onto the production one is the same rule `rewrite_host()`
    applies, and it is safe here because every URL that reaches this function is
    already a court URL: either an assigned one, or a link that has passed the
    production-host filter in `_absolute_help_url()`.

    The query is kept verbatim — query *values* are case-sensitive — and the
    scheme is ignored, so `http://` and `https://` spellings collapse to one
    entry.
    """
    raw = (url or "").strip()

    try:
        parts = urlparse(raw)
    except (ValueError, TypeError):
        # Unparseable input still needs a stable key so it de-duplicates against
        # itself rather than being reported once per occurrence.
        return raw.lower()

    host = PRODUCTION_HOST if parts.hostname else ""
    key = f"{host}{parts.path.lower()}"
    if parts.query:
        key = f"{key}?{parts.query}"
    return key


def _absolute_help_url(href: str, base_url: str) -> str | None:
    """Resolve one `href` to an absolute `/help/` URL on the court host, or None.

    `base_url` is the canonical URL the HTML came from, so relative hrefs — which
    is most of what this site uses — resolve against the page that contained
    them.

    None means "not a discovery", which covers: empty and same-page (`#...`)
    hrefs, non-HTTP schemes, any host other than `courts.delaware.gov`, paths
    outside `/help/`, and non-HTML assets.

    The host test is strict rather than reusing `rewrite_host()`: a link to a
    staging host is a finding about *that page's markup*, not a page this corpus
    is missing, and rewriting it here would also file a `host_rewrites` entry in
    the Run_Report for a URL nothing ever fetched (Req 5.2).

    The fragment is stripped from the result, since `page.aspx#fees` and
    `page.aspx` are one page to fetch.
    """
    href = (href or "").strip()
    if not href or href.startswith("#"):
        return None

    try:
        parts = urlparse(urljoin(base_url, href))
    except (ValueError, TypeError):
        return None

    if parts.scheme.lower() not in _DISCOVERY_SCHEMES:
        return None
    if (parts.hostname or "").lower() != PRODUCTION_HOST:
        return None

    path = parts.path.lower()
    if not path.startswith(_HELP_PATH_PREFIX) or path.endswith(_NON_PAGE_SUFFIXES):
        return None

    return urlunparse(parts._replace(fragment=""))


def _discovery_soup(
    html: str,
    base_url: str,
    ctx: RunContext | None = None,
) -> BeautifulSoup | None:
    """Parse `html` for link extraction, or None when it cannot be parsed.

    `lxml` first, matching `extractor.py`, with `html.parser` as a fallback so a
    missing `lxml` degrades rather than failing the page. Discovery is a
    reporting extra: an unparseable body warns and yields no links, and never
    interferes with the fetch that produced it.
    """
    last_exc: Exception | None = None

    for parser in ("lxml", "html.parser"):
        try:
            return BeautifulSoup(html, parser)
        except Exception as exc:  # noqa: BLE001 - a parser quirk must not end the run
            last_exc = exc

    _warn(
        ctx,
        f"Link discovery skipped for {base_url!r}: the HTML could not be parsed "
        f"({last_exc}). The page itself is unaffected.",
    )
    return None


def discover_links(
    html: str | None,
    base_url: str,
    known_urls: Iterable[str] | None = None,
    ctx: RunContext | None = None,
) -> list[str]:
    """Absolute `courts.delaware.gov/help/` URLs linked from `html` (Req 24.1).

    Returns them in first-seen document order, de-duplicated, with `base_url`
    itself and everything in `known_urls` removed — so what comes back is the set
    of `/help/` pages this page points at that the run does not already cover.

    `known_urls` is normally the assigned URL_List; `fetch_all()` passes it, which
    is what makes the result "not already in the URL_List". Called directly with
    `known_urls` omitted, only self-links are dropped.

    Nothing here fetches anything, and no caller does either: the return value
    goes to `RunContext.discovered_links` for the Run_Report and the run ends
    there (Req 24.2). Whether a discovered page is worth adding to the URL_List
    is a curation decision for an operator, taken between runs (Req 24.4).

    This function only runs when `--discover-links` is passed. `fetch_all()`
    gates every call on the flag, so a default run performs no link extraction at
    all (Req 24.3) — not extraction whose results are thrown away.

    An empty, missing, or unparseable body returns an empty list rather than
    raising: discovery must not be able to fail a fetch that already succeeded.
    """
    if not html or not html.strip():
        return []

    soup = _discovery_soup(html, base_url, ctx)
    if soup is None:
        return []

    excluded = {_discovery_key(base_url)}
    for url in known_urls or ():
        excluded.add(_discovery_key(url))

    found: list[str] = []
    seen: set[str] = set()

    try:
        anchors = soup.find_all("a", href=True)
    except Exception as exc:  # noqa: BLE001 - see _discovery_soup
        _warn(
            ctx,
            f"Link discovery failed for {base_url!r} while scanning anchors "
            f"({exc}). The page itself is unaffected.",
        )
        return []

    for anchor in anchors:
        candidate = _absolute_help_url(anchor.get("href"), base_url)
        if candidate is None:
            continue

        key = _discovery_key(candidate)
        if key in excluded or key in seen:
            continue

        seen.add(key)
        found.append(candidate)

    return found


def _collect_discovered_links(
    result: FetchResult,
    known_keys: set[str],
    ctx: RunContext | None = None,
) -> None:
    """Append this page's new `/help/` links to `ctx.discovered_links` (Req 24.1).

    `known_keys` holds `_discovery_key()` values for the assigned URL_List plus
    everything discovered so far, and grows as links are found, so a page linked
    from ten others is reported once (Req 24.1) rather than ten times.

    Only `status="ok"` results carry a body worth scanning. A soft-404 body is
    deliberately dropped at detection (`html=None`), and scanning a dead page's
    "perhaps the links below can help you find your way" block would fill the
    report with the site's generic help menu.
    """
    if result.status != "ok" or not result.html:
        return

    # Passing no `known_urls` and filtering on `known_keys` instead keeps the
    # assigned list from being re-normalised once per page.
    for link in discover_links(result.html, result.canonical_url, ctx=ctx):
        key = _discovery_key(link)
        if key in known_keys:
            continue

        known_keys.add(key)
        if ctx is not None:
            ctx.discovered_links.append(link)


# --- Whole-list fetch --------------------------------------------------------

# Non-success statuses that belong in `broken_links.csv`. `robots_blocked` is
# deliberately absent: nothing is wrong with a page we were asked not to fetch,
# so it is reported in the Run_Report only (Req 2.2, 7.1).
_BROKEN_LINK_STATUSES = frozenset({"soft_404", "hard_failure", "cache_error"})


def fetch_all(
    urls: list[str],
    use_cache: bool = False,
    ctx: RunContext | None = None,
    discover_links: bool = False,
) -> list[FetchResult]:
    """Fetch every assigned URL, honouring the cache, robots.txt, and the rate limit.

    Returns one `FetchResult` per input URL, in input order, successes and
    failures alike — the reporter needs the failures and the counts have to add
    up to the number of URLs attempted (Req 19.2).

    Per URL, in order:

    1. `rewrite_host()` — everything after this point works on the canonical URL,
       so robots rules, the rate limit, and the cache key all key off the host
       that is actually served (Req 5.1).
    2. Cache hit and `use_cache`: served from disk, no network (Req 16.2).
    3. Otherwise `check_robots()`, then `fetch_with_retry()`, then `write_cache()`
       on success (Req 2.2, 16.1).

    Two things follow from that ordering, both deliberate:

    - **robots.txt is only consulted when something is about to be fetched.**
      `init_robots_parser()` is itself an HTTP request, so calling it up-front
      would break Req 16.3 — a fully cached run must make *zero* outbound
      requests. A cache hit needs no permission to fetch because it does not
      fetch.
    - **A cache miss under `--use-cache` still goes to the network.** Req 16.2
      covers URLs that have an entry; the rest are fetched and cached so the next
      run is complete. The no-fallback rule (Req 16.4) is about a *failed read*
      of an entry that exists, and that path returns `cache_error` without
      touching the network.

    Failures land on `ctx.broken_links` as they happen, so a run that dies later
    still has the rows the Courts' web team cares about. Nothing here raises for
    a single bad URL: 60 pages must not hinge on one of them (Req 4.2, 6.2, 16.4).

    `discover_links` is the `--discover-links` flag. When True, every successfully
    fetched body is scanned for `/help/` links not already in `urls`, and the new
    ones accumulate on `ctx.discovered_links` for the Run_Report (Req 24.1). They
    are *never* added to the work list: this loop iterates `urls` and nothing
    else, so a discovered page is not fetched, cached, or extracted during this
    run (Req 24.2). When False — the default — no link extraction happens at all
    (Req 24.3). The parameter deliberately carries the flag's name and shadows the
    module-level `discover_links()` inside this function; the scan is delegated to
    `_collect_discovered_links()`, so the function is never needed here.
    """
    results: list[FetchResult] = []

    # Seeded from the assigned list so a page linking back into the URL_List
    # reports nothing new, then grown per discovery to de-duplicate across pages.
    known_keys = {_discovery_key(url) for url in urls} if discover_links else set()

    if discover_links and ctx is None:
        _warn(
            None,
            "Link discovery was requested without a RunContext; discovered links "
            "have nowhere to be recorded and will not reach the Run_Report.",
        )

    for url in urls:
        canonical_url, rewritten = rewrite_host(url, ctx)
        original_url = url if rewritten else None

        if use_cache and has_cache(canonical_url):
            result = fetch_from_cache(canonical_url, ctx=ctx, original_url=original_url)
        elif not check_robots(canonical_url, ctx):
            result = _result(
                canonical_url,
                status="robots_blocked",
                original_url=original_url,
                failure_reason="robots blocked",
            )
        else:
            result = fetch_with_retry(canonical_url, ctx=ctx, original_url=original_url)
            if result.status == "ok" and result.html:
                write_cache(canonical_url, result.html, ctx)

        results.append(result)

        if ctx is not None and result.status in _BROKEN_LINK_STATUSES:
            ctx.broken_links.append(result)

        # Reporting only — this never feeds back into the loop (Req 24.2).
        if discover_links:
            _collect_discovered_links(result, known_keys, ctx)

    return results
