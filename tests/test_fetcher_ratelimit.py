"""Property test for the courtesy rate limiter in `ingest.fetcher` (Req 3.1, 3.2).

**Property 5: Rate Limit Guarantee**

**Validates: Requirements 3.1**

Requirement 3.1 allows no tolerance: consecutive HTTP requests to
`courts.delaware.gov` must be at least 1.0 seconds apart. Requirement 3.2 scopes
that limit to the court web server only — an AWS call path must never be delayed
by it, or 8 concurrent Bedrock embedding requests would serialise into a crawl.

The property is checked two ways:

1. Against a fake monotonic clock, over many randomly generated sequences that
   mix court-host and AWS-style URLs with random amounts of intervening work.
   The fake clock keeps the suite fast and lets us simulate `time.sleep()`
   returning marginally early, which is the case the limiter's top-up loop
   exists for and the one a real-clock test would almost never hit.
2. Against the real clock once, so the guarantee is confirmed against real
   `time.monotonic()`/`time.sleep()` behaviour and not just our fake.

No test in this file makes a network request: `requests.get` is replaced with a
recorder that stamps the monotonic time each "request" was issued, which is
exactly the quantity Req 3.1 constrains.
"""

import random
import time

import pytest

from ingest import fetcher
from ingest.config import PRODUCTION_HOST, RATE_LIMIT_SECONDS

# Floating-point slack. Not a timing tolerance — Req 3.1 permits none. The
# limiter reaches its deadline by adding a computed remainder to a float clock
# reading, and `(a + (b - a))` is not guaranteed to equal `b` exactly in binary
# floating point. One nanosecond absorbs that representation error without
# admitting any real timing shortfall.
FP_SLACK = 1e-9

COURT_URLS = [
    "https://courts.delaware.gov/help/fees/jpfees.aspx",
    "https://courts.delaware.gov/help/changename/",
    "https://courts.delaware.gov/help/jpglossary.aspx",
    "https://courts.delaware.gov/robots.txt",
    # Post-rewrite form of the dev host in the assigned list: by the time the
    # limiter sees a URL, `rewrite_host()` has already mapped it here, so it is
    # rate limited like any other court page (Req 3.1).
    "https://courts.delaware.gov/help/proceedings/ccp_nonjurytrial.aspx",
]

# AWS endpoints stand in for the embedder's call path (Req 3.2).
AWS_URLS = [
    "https://bedrock-runtime.us-west-2.amazonaws.com/model/some.embed-model/invoke",
    "https://bedrock.us-west-2.amazonaws.com/foundation-models",
    "https://sts.us-west-2.amazonaws.com/",
]


# --- Test doubles ------------------------------------------------------------

class FakeClock:
    """A controllable stand-in for `time.monotonic()` and `time.sleep()`.

    `sleep()` advances the clock instead of blocking, so a test covering dozens
    of rate-limited requests runs instantly.

    `early_return_sleeps` makes the first N sleeps return before their full
    duration has elapsed, which is what real `time.sleep()` is allowed to do.
    Only the first N so the limiter's re-check loop provably converges; if every
    sleep fell short the loop would spin forever, which is a property of this
    fake, not of the code under test.
    """

    def __init__(self, start=1000.0, early_return_sleeps=0, early_fraction=0.6):
        self.now = start
        self.sleeps = []
        self._early_remaining = early_return_sleeps
        self._early_fraction = early_fraction

    def monotonic(self):
        return self.now

    def sleep(self, duration):
        assert duration > 0, f"the limiter should never sleep for {duration!r}"
        self.sleeps.append(duration)
        if self._early_remaining > 0:
            self._early_remaining -= 1
            self.now += duration * self._early_fraction
        else:
            self.now += duration

    def advance(self, seconds):
        """Simulate time passing outside the limiter (the request itself, parsing)."""
        self.now += seconds


class FakeResponse:
    """Minimal stand-in for the `requests.Response` the robots.txt path reads."""

    status_code = 200
    text = "User-agent: *\nDisallow:\n"


class RequestRecorder:
    """Replacement for `requests.get` that records when each request was issued.

    Records `time.monotonic()` rather than wall-clock time because that is the
    clock Req 3.1 is enforced on, and because the fake clock tests patch it.
    """

    def __init__(self):
        self.urls = []
        self.timestamps = []

    def __call__(self, url, **kwargs):
        self.urls.append(url)
        self.timestamps.append(time.monotonic())
        return FakeResponse()


# --- Fixtures ----------------------------------------------------------------

@pytest.fixture(autouse=True)
def reset_fetcher_state():
    """Clear the fetcher's module-level state around every test.

    `_last_court_request` and the memoised `_robots_parser` outlive a single
    test, so without this a later test would inherit an earlier test's fake
    clock reading and the spacing assertions would be meaningless.
    """
    fetcher._last_court_request = None
    fetcher._robots_parser = None
    yield
    fetcher._last_court_request = None
    fetcher._robots_parser = None


@pytest.fixture
def recorder(monkeypatch):
    """Install the request recorder in place of `ingest.fetcher.requests.get`."""
    rec = RequestRecorder()
    monkeypatch.setattr(fetcher.requests, "get", rec)
    return rec


def install_clock(monkeypatch, clock):
    """Point the fetcher's `time.monotonic`/`time.sleep` at a fake clock.

    `fetcher.time` is the stdlib `time` module, so these are patched there;
    `monkeypatch` restores both at teardown.
    """
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "sleep", clock.sleep)


def fetch_robots(recorder):
    """Drive one real rate-limited request through the fetcher.

    `init_robots_parser()` is the fetcher's own code path that calls
    `_enforce_rate_limit()` and then `requests.get()`. Clearing the memo first
    forces a fresh request each time, which gives us a genuine sequence of
    limiter-then-request calls without depending on `fetch_with_retry`.
    """
    fetcher._robots_parser = None
    fetcher.init_robots_parser()


def assert_spacing(timestamps):
    """Every consecutive pair of court requests is at least 1.0s apart (Req 3.1)."""
    gaps = [b - a for a, b in zip(timestamps, timestamps[1:])]
    for index, gap in enumerate(gaps):
        assert gap >= RATE_LIMIT_SECONDS - FP_SLACK, (
            f"requests {index} and {index + 1} were {gap:.6f}s apart; "
            f"Req 3.1 requires at least {RATE_LIMIT_SECONDS}s"
        )
    return gaps


# --- Property 5: Rate Limit Guarantee ----------------------------------------

@pytest.mark.parametrize("seed", range(25))
def test_property_rate_limit_guarantee(seed, monkeypatch):
    """Court-host requests are >= 1.0s apart; AWS-path calls are never delayed.

    Each seed builds a different sequence of court and AWS URLs with random
    intervening work, including work that already exceeds the interval (so the
    limiter must not sleep) and work far shorter than it (so it must).

    **Validates: Requirements 3.1**
    """
    rng = random.Random(seed)
    clock = FakeClock(early_return_sleeps=rng.randint(0, 3))
    install_clock(monkeypatch, clock)

    sequence = [
        (rng.choice(COURT_URLS) if rng.random() < 0.65 else rng.choice(AWS_URLS))
        for _ in range(rng.randint(2, 25))
    ]
    # Every sequence must exercise both paths, otherwise a seed could pass while
    # only ever testing one half of the property.
    sequence[0] = rng.choice(COURT_URLS)
    sequence[1] = rng.choice(AWS_URLS)
    sequence.append(rng.choice(COURT_URLS))

    court_requests = []

    for url in sequence:
        # Work between requests: sometimes longer than the interval, usually not.
        clock.advance(rng.choice([0.0, rng.uniform(0.0, 0.9), rng.uniform(1.0, 3.0)]))

        sleeps_before = len(clock.sleeps)
        last_before = fetcher._last_court_request

        fetcher._enforce_rate_limit(url)

        if fetcher.is_court_host(url):
            court_requests.append(clock.monotonic())
        else:
            # Req 3.2: an AWS call neither waits nor disturbs the court-host
            # bookkeeping, so it cannot push the next court request out either.
            assert len(clock.sleeps) == sleeps_before, (
                f"the limiter slept for the non-court URL {url!r}"
            )
            assert fetcher._last_court_request == last_before, (
                f"the non-court URL {url!r} updated the court-host timestamp"
            )

    assert len(court_requests) >= 2, "sequence did not produce two court requests"
    assert_spacing(court_requests)


@pytest.mark.parametrize("seed", range(5))
def test_property_holds_through_mocked_requests_get(seed, monkeypatch, recorder):
    """The property holds for the timestamps of the `requests.get` calls themselves.

    Same guarantee as above, measured one layer out: the fetcher's real
    robots.txt path runs end to end, and the interval is read off the mocked
    `requests.get` invocations rather than off the limiter's return.

    **Validates: Requirements 3.1**
    """
    rng = random.Random(seed)
    clock = FakeClock(early_return_sleeps=rng.randint(0, 2))
    install_clock(monkeypatch, clock)

    for _ in range(rng.randint(3, 8)):
        clock.advance(rng.uniform(0.0, 1.5))
        fetch_robots(recorder)
        # Interleave AWS-path calls to confirm they do not consume the interval.
        for aws_url in AWS_URLS:
            fetcher._enforce_rate_limit(aws_url)

    assert len(recorder.timestamps) >= 3
    assert all(PRODUCTION_HOST in url for url in recorder.urls)
    assert_spacing(recorder.timestamps)


def test_short_sleep_is_topped_up(monkeypatch, recorder):
    """A `time.sleep()` that returns early is topped up, not accepted (Req 3.1).

    Req 3.1 is stated with no tolerance, so the limiter re-checks the clock after
    sleeping. With a clock whose first sleep covers only 60% of the requested
    duration, a single-sleep implementation would issue the second request early.

    **Validates: Requirements 3.1**
    """
    clock = FakeClock(early_return_sleeps=1, early_fraction=0.6)
    install_clock(monkeypatch, clock)

    fetch_robots(recorder)
    fetch_robots(recorder)

    assert len(clock.sleeps) > 1, "the limiter accepted a short sleep without re-checking"
    assert_spacing(recorder.timestamps)


# --- Real-clock confirmation --------------------------------------------------

def test_consecutive_court_requests_are_spaced_on_the_real_clock(recorder):
    """Two real court-host requests land at least 1.0s apart (Req 3.1).

    Deliberately uses the real `time.monotonic()` and `time.sleep()` rather than
    the fake, so the guarantee is confirmed against the clock the pipeline
    actually runs on. Costs about one second, which is the point.
    """
    started = time.monotonic()
    fetch_robots(recorder)
    fetch_robots(recorder)
    elapsed = time.monotonic() - started

    assert len(recorder.timestamps) == 2
    gaps = assert_spacing(recorder.timestamps)
    assert elapsed >= RATE_LIMIT_SECONDS - FP_SLACK
    # A courtesy limit, not a stall: the wait should be about the interval.
    assert gaps[0] < RATE_LIMIT_SECONDS + 1.0


def test_aws_call_path_is_not_delayed(recorder):
    """AWS-style calls are never rate limited, even right after a court request.

    This is the guarantee that keeps 8 concurrent Bedrock embedding requests
    concurrent (Req 3.2, 15.1). Run on the real clock: if the interval leaked
    onto the AWS path, 30 calls would take 30 seconds instead of no time at all.
    """
    fetch_robots(recorder)  # arms the limiter: a court request just happened

    started = time.monotonic()
    for _ in range(10):
        for aws_url in AWS_URLS:
            fetcher._enforce_rate_limit(aws_url)
    elapsed = time.monotonic() - started

    assert elapsed < 0.1, (
        f"30 AWS-path calls took {elapsed:.3f}s; the court-host courtesy limit "
        f"must not apply to AWS requests (Req 3.2)"
    )


def test_is_court_host_separates_the_two_paths():
    """`is_court_host` is the switch Req 3.2 depends on, so pin its behaviour."""
    assert fetcher.is_court_host("https://courts.delaware.gov/help/fees/jpfees.aspx")
    assert fetcher.is_court_host("http://COURTS.DELAWARE.GOV/help/")
    assert fetcher.is_court_host("https://courts.delaware.gov:443/robots.txt")

    for aws_url in AWS_URLS:
        assert not fetcher.is_court_host(aws_url)
    # Pre-rewrite dev host: not the court host yet. `rewrite_host()` maps it onto
    # the production host before fetching, which is what brings it under Req 3.1.
    assert not fetcher.is_court_host(
        "https://dev.courts.state.de.us/help/proceedings/ccp_nonjurytrial.aspx"
    )
    assert not fetcher.is_court_host("not a url at all")


def test_first_court_request_is_not_delayed(monkeypatch, recorder):
    """Nothing waits before the first request — there is no prior one to space from."""
    clock = FakeClock()
    install_clock(monkeypatch, clock)

    fetch_robots(recorder)

    assert clock.sleeps == []
    assert fetcher._last_court_request is not None
