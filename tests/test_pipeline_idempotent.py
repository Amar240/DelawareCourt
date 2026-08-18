"""Property test for idempotent pipeline output (Req 16.2, 16.3, 17.1, 21.2).

**Property 6: Idempotent Output**

**Validates: Requirements 16.2, 16.3, 17.1, 21.2**

Running `python -m ingest --use-cache` twice over the same cache must produce the
same `corpus.jsonl` — not an equivalent one, the same bytes. That is the property
an operator actually relies on: it is what makes a cached re-run a safe thing to
do while iterating on the chunker or the report, and it is what lets two people
compare corpora by hash instead of by eye.

Byte-identity is a strict claim, so it is worth naming what could break it. Every
value on a corpus line is derived from the cached HTML and the URL — `chunk_id`
and `page_id` from the URL, `text` and `content_sha1` from the body,
`token_estimate` from the text — except one. `fetched_at` is a timestamp, and a
timestamp is the obvious way to make two runs differ. It does not, because a
cache hit reports the *entry's* mtime rather than "now" (`_cached_fetched_at()`):
the run reports when the HTML was fetched, which is both the honest answer and a
stable one, since reading an entry does not touch it. These tests are what pin
that down — `test_fetched_at_is_the_cache_entry_mtime` asserts the timestamp
against an mtime set to a fixed date, and
`test_cached_reruns_do_not_touch_the_cache` asserts the runs leave the entries
alone. Nothing here rewrites a cache file between runs, deliberately.

The second half of the property is Req 17.1: the corpus holds no vectors. So the
embedder is the one component whose determinism the corpus does *not* depend on,
and `test_corpus_survives_a_nondeterministic_embedder` proves it by running with
an embedder that returns fresh random vectors every call — `vectors.npy` changes,
`corpus.jsonl` does not.

Req 16.3 is asserted on every run in this file: `requests.get` is replaced with a
double that raises if it is called at all, so a fully cached run provably issues
zero outbound HTTP requests, robots.txt included. Two module-level witnesses back
it up — no robots parser was built and the rate limiter was never armed.

Everything runs against `tmp_path`: the cache, the URL list, and all five
artifacts are redirected there, so no test here reads or writes `data/`, reaches
the network, or calls AWS. Bedrock is stubbed at `discover_model()`/`embed_all()`
and the client constructors are booby-trapped; `verifier.verify()` is stubbed
because the real one makes live requests against the court host by design.
"""

import hashlib
import json
import os
import random
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest

from ingest import __main__ as cli
from ingest import embedder, fetcher, verifier
from ingest.config import PRODUCTION_HOST, SCRAPED_BY
from ingest.models import page_id_for
from ingest.store import CORPUS_FIELDS

# Stub embedding width. The corpus carries no vectors (Req 17.1), so the only
# thing this has to be is consistent within a run.
DIMENSION = 8

ROBOTS_URL = f"https://{PRODUCTION_HOST}/robots.txt"

STUB_MODEL_ID = "amazon.titan-embed-text-v2:0"

# The non-production URL in the assigned list. Included in the fixture sets so
# the rewrite path (Req 5.1) is part of what has to come out identical: the page
# is cached under its *canonical* key, and a second run has to find it there.
DEV_URL = "https://dev.courts.state.de.us/help/proceedings/ccp_nonjurytrial.aspx"
DEV_URL_REWRITTEN = (
    "https://courts.delaware.gov/help/proceedings/ccp_nonjurytrial.aspx"
)

# Real assigned URLs, so the metadata derivation the corpus lines carry (court
# from the filename prefix, topic from the path, the glossary page type) is
# exercised on the shapes the pipeline actually meets rather than on invented
# ones: three courts, a directory-style URL, a Spanish page, a glossary page.
ASSIGNED_URLS = [
    "https://courts.delaware.gov/help/fees/jpfees.aspx",
    "https://courts.delaware.gov/help/fees/ccpfees.aspx",
    "https://courts.delaware.gov/help/judgments/jp-revive.aspx",
    "https://courts.delaware.gov/help/proceedings/jpglossary.aspx",
    "https://courts.delaware.gov/help/proceedings/fc_criminal-spanish.aspx",
    "https://courts.delaware.gov/help/changename/",
    DEV_URL,
]

# A fixed past date for the cache entries' mtime. Far enough from "now" that a
# `fetched_at` restamped at read time could not coincide with it by accident.
PINNED_MTIME = 1_745_000_000  # 2025-04-18T18:13:20+00:00
PINNED_FETCHED_AT = "2025-04-18T18:13:20+00:00"

# Artifact path names on `ingest.__main__` mapped to the `Sandbox` attribute that
# replaces each one. They are module-level imports from config, so rebinding them
# on that module is what keeps a run out of the real `data/`.
ARTIFACT_PATHS = {
    "CORPUS_PATH": "corpus",
    "VECTORS_PATH": "vectors",
    "GLOSSARY_PATH": "glossary",
    "BROKEN_LINKS_PATH": "broken_links",
    "REPORT_PATH": "report",
}


# --- Fixture HTML -------------------------------------------------------------

SENTENCES = [
    "The clerk of the court cannot give you legal advice about your {slug} case, "
    "but the clerk can tell you which form to file and what the fee will be.",
    "You must serve every party you are suing before the court will schedule a "
    "hearing on your {slug} matter.",
    "If you cannot afford the filing fee, you may ask the court to waive it by "
    "filing an affidavit of indigency along with your {slug} paperwork.",
    "Bring two copies of every document to the counter: one for the court and "
    "one for the party on the other side of your {slug} case.",
    "The court reviews {slug} filings for completeness, not for accuracy, so a "
    "complete form is not the same thing as a winning one.",
    "A judgment entered in a {slug} case remains enforceable for five years and "
    "may be revived once before it expires.",
    "Interpretation services are available at no cost; ask the clerk when you "
    "file your {slug} papers so an interpreter can be scheduled.",
]


def paragraph(rng, slug):
    """One paragraph of plausible self-help prose about `slug`."""
    count = rng.randint(3, 7)
    return " ".join(rng.choice(SENTENCES).format(slug=slug) for _ in range(count))


def prose_page(rng, slug, paragraphs):
    """A prose help page with `paragraphs` bodies of text and a fee table.

    Length is varied by the caller so the fixture set contains both single-chunk
    and multi-chunk pages: the chunker's 500-800 token window and its ~100 token
    overlap are the part of the corpus most likely to drift between runs, and a
    one-chunk page would never exercise them.
    """
    body = "\n".join(
        f"    <p>{paragraph(rng, slug)}</p>" for _ in range(paragraphs)
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head><title>{slug.title()} Information - Help &amp; Support - Delaware Courts</title></head>
<body>
  <nav id="mainmenu"><a href="/">Home</a><a href="/help/">Help &amp; Support</a></nav>
  <div id="content">
    <h1>{slug.title()} Information</h1>
{body}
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
      <li>The name and address of every party &mdash; the court&rsquo;s copy included</li>
    </ul>
  </div>
  <footer><p>&copy; Delaware Courts. Contact the court for assistance.</p></footer>
</body>
</html>
"""


def spanish_page(rng, slug):
    """A Spanish-language page, so the corpus `language` field is not all `en`.

    Accented characters are the point: they round-trip through the UTF-8 cache
    and then through `json.dumps(..., ensure_ascii=False)`, and a corpus that is
    byte-identical has to reproduce them exactly both times.
    """
    body = "\n".join(
        f"    <p>{paragraph(rng, slug)}</p>" for _ in range(rng.randint(3, 5))
    )
    return f"""<!DOCTYPE html>
<html lang="es">
<head><title>Informaci&oacute;n sobre {slug} - Help &amp; Support - Delaware Courts</title></head>
<body>
  <nav id="mainmenu"><a href="/">Inicio</a></nav>
  <div id="content">
    <h1>Informaci&oacute;n sobre {slug}</h1>
    <p>Esta p&aacute;gina explica el proceso de {slug} en la Corte de Familia.
       El secretario no puede darle consejos legales, pero s&iacute; puede
       decirle qu&eacute; formulario debe presentar y cu&aacute;l es el costo de
       la presentaci&oacute;n. Los servicios de traducci&oacute;n son gratuitos
       &mdash; preg&uacute;ntele al secretario cuando presente sus documentos.</p>
{body}
  </div>
</body>
</html>
"""


def glossary_page(rng, slug):
    """A glossary page in the markup the parser expects: letter heading, bold term.

    Included so `glossary.jsonl` is a non-empty artifact in these runs. The
    glossary is written in parser order with no timestamp of its own, so it is
    byte-stable for the same reason the corpus is, and it is asserted alongside.
    """
    terms = [
        ("Affidavit", "a written statement of facts sworn to before a notary."),
        ("Arraignment", "the first court appearance, where the charge is read."),
        ("Prothonotary", "the clerk of the Superior Court &mdash; keeper of the record."),
        ("Continuance", "a postponement of a scheduled hearing to a later date."),
        ("Nonsuit", "dismissal of a case when the plaintiff does not appear."),
    ]
    count = rng.randint(3, len(terms))
    entries = "\n".join(
        f"    <p><strong>{term}</strong> - {definition}</p>"
        for term, definition in terms[:count]
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head><title>{slug.title()} Glossary - Help &amp; Support - Delaware Courts</title></head>
<body>
  <nav id="mainmenu"><a href="/">Home</a></nav>
  <div id="content">
    <h1>{slug.title()} Glossary</h1>
    <p>These plain-language definitions explain the words used in court papers.</p>
    <h2 id="A">A</h2>
{entries}
  </div>
</body>
</html>
"""


def fixture_bodies(rng, urls):
    """A body per canonical URL, shape chosen from the URL like the real site.

    Glossary URLs get glossary markup and the Spanish page gets Spanish prose,
    because the extractor derives `page_type` and `language` from those pages'
    own content and URL — feeding uniform bodies would make the corpus lines
    uniform too and hide any field that is not actually reproduced.
    """
    bodies = {}
    for index, url in enumerate(urls):
        slug = url.rstrip("/").rsplit("/", 1)[-1].replace(".aspx", "") or "help"
        if "glossary" in url:
            bodies[url] = glossary_page(rng, slug)
        elif "spanish" in url:
            bodies[url] = spanish_page(rng, slug)
        else:
            # 1-4 paragraphs on top of the table and list: enough spread that
            # some pages chunk once and some chunk several times.
            bodies[url] = prose_page(rng, f"{slug}-{index}", rng.randint(1, 4))
    return bodies


# --- Test doubles -------------------------------------------------------------

class NoNetwork:
    """Replacement for `requests.get` that fails the test if anything is fetched.

    The teeth behind Req 16.3. Counting calls afterwards would let a stray
    request happen and merely report it; raising at the call site means a fully
    cached run provably issues nothing.
    """

    def __init__(self):
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append(url)
        raise AssertionError(
            f"outbound request to {url!r} during a fully cached run; Req 16.3 "
            f"requires zero HTTP requests when every URL is cached"
        )


class NoAWS:
    """Replacement for the Bedrock client constructors. Never legitimately called.

    `discover_model()` and `embed_all()` are both stubbed, so any call reaching
    here means the pipeline found a second route to AWS.
    """

    def __init__(self, name):
        self.name = name

    def __call__(self, *args, **kwargs):
        raise AssertionError(
            f"embedder.{self.name}() was called; these tests must never reach AWS"
        )


class StubEmbedder:
    """Deterministic stand-in for the embed phase: one vector per chunk text.

    The vector is derived from a SHA-256 of the chunk text, so the same corpus
    yields the same `vectors.npy` and the byte-identity assertion covers both
    artifacts rather than just the one that holds no floats.

    Records the chunk ids it saw per call, which is how the tests confirm the
    second run really re-embedded the same chunks in the same order instead of
    short-circuiting somewhere.
    """

    def __init__(self):
        self.calls = []

    def discover_model(self, client=None):
        return STUB_MODEL_ID

    def resolved_model_id(self):
        return STUB_MODEL_ID

    def vector_for(self, text):
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        return [byte / 255.0 for byte in digest[:DIMENSION]]

    def embed_all(self, chunks, model_id, concurrency=None, ctx=None, client=None):
        assert model_id == STUB_MODEL_ID
        self.calls.append([chunk.chunk_id for chunk in chunks])
        return [self.vector_for(chunk.text) for chunk in chunks]


class DriftingEmbedder(StubEmbedder):
    """An embedder that returns different vectors on every call.

    Stands in for the thing Req 17.1 makes harmless: because `corpus.jsonl`
    carries no vectors, an embedder that is not reproducible changes
    `vectors.npy` and nothing else. The rows stay the same width so the store's
    ragged-batch check is not what the test ends up measuring.
    """

    def __init__(self):
        super().__init__()
        self.rng = random.Random(20260417)

    def embed_all(self, chunks, model_id, concurrency=None, ctx=None, client=None):
        self.calls.append([chunk.chunk_id for chunk in chunks])
        return [
            [self.rng.random() for _ in range(DIMENSION)] for _ in chunks
        ]


class VerifierSpy:
    """Replacement for `verifier.verify`, which makes live requests by design.

    Records the corpus path it was handed so the tests can still assert the
    ninth phase ran (Req 21.2) without a single request leaving the machine.
    """

    def __init__(self):
        self.calls = []

    def __call__(self, corpus_path=None, sample_size=None):
        self.calls.append((corpus_path, sample_size))


# --- Sandbox ------------------------------------------------------------------

class Sandbox:
    """A whole pipeline run redirected into `tmp_path`, with no network or AWS.

    Holds the fixture cache and the artifact paths, and knows how to run the CLI
    and snapshot the bytes it produced. One instance per test, so two runs inside
    a test share a cache and a set of output paths — which is the setup Property
    6 is about.
    """

    def __init__(self, tmp_path, blocked, verify_spy):
        self.tmp_path = tmp_path
        self.blocked = blocked
        self.verify_spy = verify_spy
        self.url_list = tmp_path / "assigned_urls.txt"
        self.corpus = tmp_path / "corpus.jsonl"
        self.vectors = tmp_path / "vectors.npy"
        self.glossary = tmp_path / "glossary.jsonl"
        self.broken_links = tmp_path / "broken_links.csv"
        self.report = tmp_path / "ingest_report.md"

    # -- setup --

    def seed(self, urls, bodies, mtime=PINNED_MTIME):
        """Write the URL list and a cache entry per body; pin the entries' mtime.

        `bodies` is keyed by *canonical* URL, matching the cache: a rewritten
        host is filed under the production URL, so the dev URL in `urls` finds
        its entry only if the pipeline rewrites before it looks (Req 5.1, 16.1).

        The mtime is pinned rather than left as "now" because a cache hit's
        `fetched_at` is that mtime — pinning it makes the timestamp in the corpus
        a value the test can name, instead of one it can only compare against
        itself.
        """
        self.url_list.write_text("\n".join(urls) + "\n", encoding="utf-8")

        for url, html in bodies.items():
            assert fetcher.write_cache(url, html) is True
            path = fetcher.cache_path(url)
            os.utime(path, (mtime, mtime))
            assert fetcher.has_cache(url)

    # -- running --

    def run(self, argv=("--use-cache",)):
        """Run the CLI once and return its exit code, asserting nothing went out."""
        code = cli.main(list(argv))

        assert self.blocked.calls == [], (
            "Req 16.3: a fully cached run made outbound requests: "
            f"{self.blocked.calls}"
        )
        assert fetcher._robots_parser is None, (
            "robots.txt was fetched during a fully cached run (Req 16.3)"
        )
        assert fetcher._last_court_request is None, (
            "the courtesy rate limiter was armed, so something hit the court host"
        )
        return code

    # -- inspecting --

    def snapshot(self):
        """The bytes of every artifact the run produced, keyed by filename."""
        return {
            path.name: path.read_bytes()
            for path in (
                self.corpus,
                self.vectors,
                self.glossary,
                self.broken_links,
                self.report,
            )
        }

    def corpus_lines(self):
        """`corpus.jsonl` parsed into dicts, in file order."""
        text = self.corpus.read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def cache_state(self):
        """`{filename: (bytes, mtime_ns)}` for every entry in the cache directory.

        The witness for "the runs did not touch the cache": if a read restamped
        or rewrote an entry, `fetched_at` would move and the corpus would stop
        being reproducible.
        """
        cache_dir = Path(fetcher.CACHE_DIR)
        return {
            entry.name: (entry.read_bytes(), entry.stat().st_mtime_ns)
            for entry in sorted(cache_dir.iterdir())
        }


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """Redirect the cache, the URL list, and all five artifacts into `tmp_path`.

    Five separate leaks to plug, and every one of them would otherwise touch a
    real resource:

    - `fetcher.CACHE_DIR` is read inside `cache_path()` at call time, so
      rebinding it here redirects every cache operation (see `test_fetcher.py`).
    - `__main__` imports the artifact paths as module-level names, so rebinding
      them on that module is what keeps the run out of `data/`.
    - `requests.get` is replaced process-wide with `NoNetwork`, which covers the
      fetcher, robots.txt, and the verifier in one move.
    - the embed phase is stubbed at both entry points, and the client
      constructors are trapped, so no test here can reach Bedrock.
    - `fetcher._robots_parser` and `_last_court_request` outlive a test; a
      leftover parser would make the "zero requests" assertion pass for the
      wrong reason, so both are cleared before and after.
    """
    monkeypatch.setattr(fetcher, "CACHE_DIR", str(tmp_path / "cache"))

    blocked = NoNetwork()
    monkeypatch.setattr(fetcher.requests, "get", blocked)

    verify_spy = VerifierSpy()
    monkeypatch.setattr(verifier, "verify", verify_spy)

    monkeypatch.setattr(embedder, "bedrock_client", NoAWS("bedrock_client"))
    monkeypatch.setattr(embedder, "bedrock_runtime_client", NoAWS("bedrock_runtime_client"))
    monkeypatch.setattr(embedder, "runtime_client", NoAWS("runtime_client"))

    box = Sandbox(tmp_path, blocked, verify_spy)

    monkeypatch.setattr(cli, "URL_LIST_PATH", str(box.url_list))
    for name, path in ARTIFACT_PATHS.items():
        monkeypatch.setattr(cli, name, str(getattr(box, path)))

    fetcher._robots_parser = None
    fetcher._last_court_request = None

    yield box

    fetcher._robots_parser = None
    fetcher._last_court_request = None


@pytest.fixture
def stub_embedder(monkeypatch):
    """Install the deterministic embed-phase stub and return it."""
    stub = StubEmbedder()
    monkeypatch.setattr(embedder, "discover_model", stub.discover_model)
    monkeypatch.setattr(embedder, "resolved_model_id", stub.resolved_model_id)
    monkeypatch.setattr(embedder, "embed_all", stub.embed_all)
    return stub


def url_set(rng):
    """A random non-empty subset of the assigned URLs, in a random order.

    Order matters as much as membership: the corpus is written in fetch order,
    so a run that sorted or de-duplicated its work list would produce a
    different file for the same pages.
    """
    urls = rng.sample(ASSIGNED_URLS, rng.randint(2, len(ASSIGNED_URLS)))
    rng.shuffle(urls)
    return urls


def canonical(url):
    """The URL the cache is keyed on: the dev host rewritten to production."""
    return DEV_URL_REWRITTEN if url == DEV_URL else url


# --- Property 6: two cached runs produce identical artifacts -------------------

@pytest.mark.parametrize("seed", range(10))
def test_property_two_cached_runs_are_byte_identical(seed, sandbox, stub_embedder):
    """`--use-cache` run twice over an untouched cache writes the same bytes.

    Each seed varies the page set, its order, and the content shapes — prose
    pages of several lengths, a table, a Spanish page, a glossary page, and
    sometimes the non-production URL that has to be rewritten before its cache
    entry can be found. Both runs read the same entries and nothing writes to
    the cache in between, which is the whole setup: the cache is the input, and
    the property is that the same input gives the same output.

    `corpus.jsonl` is the artifact the task names, and it is checked first. The
    other four are checked too, because a corpus that reproduces while the
    vectors drift is a corpus nobody can use — the two are joined by row index.

    **Validates: Requirements 16.2, 16.3, 17.1, 21.2**
    """
    rng = random.Random(seed)
    urls = url_set(rng)
    bodies = fixture_bodies(rng, [canonical(url) for url in urls])
    sandbox.seed(urls, bodies)

    assert sandbox.run() == 0, "the first cached run should complete every phase"
    first = sandbox.snapshot()
    first_cache = sandbox.cache_state()

    # A real corpus, not an empty file that would make byte-identity vacuous.
    lines = sandbox.corpus_lines()
    assert len(lines) >= len(urls), (
        f"expected at least one chunk per page, got {len(lines)} for {len(urls)} pages"
    )

    assert sandbox.run() == 0, "the second cached run should complete every phase"
    second = sandbox.snapshot()

    assert second["corpus.jsonl"] == first["corpus.jsonl"], (
        "Property 6: corpus.jsonl differs between two --use-cache runs"
    )
    assert second["vectors.npy"] == first["vectors.npy"], (
        "vectors.npy differs between two --use-cache runs, so the corpus and its "
        "embeddings are no longer reproducible as a pair"
    )
    assert second["glossary.jsonl"] == first["glossary.jsonl"]
    assert second["broken_links.csv"] == first["broken_links.csv"]

    # The cache is the input, so it has to be the same input twice over.
    assert sandbox.cache_state() == first_cache

    # Both runs did the same work rather than one of them short-circuiting: the
    # embedder saw the same chunk ids, in the same order, both times.
    assert len(stub_embedder.calls) == 2
    assert stub_embedder.calls[0] == stub_embedder.calls[1]
    assert stub_embedder.calls[0] == [line["chunk_id"] for line in lines]

    # Req 21.2: all nine phases ran, verify included, on both runs.
    assert sandbox.verify_spy.calls == [(str(sandbox.corpus), 5)] * 2


def test_second_run_produces_no_broken_links_and_a_full_corpus(sandbox, stub_embedder):
    """A fully cached run indexes every page and reports nothing broken (Req 16.2).

    Byte-identity would hold trivially if both runs failed the same way — two
    empty corpora are identical. This is the guard against that reading: every
    assigned URL is served from cache, every page reaches the corpus, and
    `broken_links.csv` holds nothing but its header row.
    """
    urls = list(ASSIGNED_URLS)
    bodies = fixture_bodies(random.Random(1), [canonical(url) for url in urls])
    sandbox.seed(urls, bodies)

    assert sandbox.run() == 0

    lines = sandbox.corpus_lines()
    page_ids = {line["page_id"] for line in lines}
    assert len(page_ids) == len(urls), (
        f"{len(page_ids)} of {len(urls)} pages reached the corpus"
    )

    broken = sandbox.broken_links.read_text(encoding="utf-8").splitlines()
    assert len(broken) == 1, f"expected only a header row, got {broken}"

    # Every line is a citable chunk stamped by this operator, which is what makes
    # the identical bytes worth having.
    for line in lines:
        assert sorted(line) == sorted(CORPUS_FIELDS)
        assert line["url"] and line["title"]
        assert line["scraped_by"] == SCRAPED_BY

    # The dev URL's page is in the corpus at all only because the rewrite happens
    # *before* the cache lookup: the entry is filed under the production key, so
    # a run that looked it up as assigned would have missed and — with no network
    # — produced no page for it (Req 5.1, 16.1).
    dev_lines = [line for line in lines if page_id_for(DEV_URL) == line["page_id"]]
    assert dev_lines, "the rewritten page never reached the corpus"
    # Identity and citation come from different URLs on this one page: `page_id`
    # hashes the URL as assigned (asserted above, via `page_id_for(DEV_URL)`) so
    # the id survives the rewrite, while metadata and the citation both come from
    # the canonical URL — a citation has to be a link the public can actually
    # open, so no dev host reaches `corpus.jsonl`.
    assert {line["court"] for line in dev_lines} == {"ccp"}
    assert {line["url"] for line in dev_lines} == {DEV_URL_REWRITTEN}


# --- The mechanism: `fetched_at` comes from the cache entry, not the clock -----

def test_fetched_at_is_the_cache_entry_mtime(sandbox, stub_embedder):
    """Every corpus line's `fetched_at` is the entry's mtime, not "now" (Req 16.2).

    This is the one field on a corpus line that is not derived from the URL or
    the body, so it is the one field that could make two runs differ. It does
    not, because a cache hit reports when the HTML was *fetched* — the entry's
    mtime — rather than when it was read back.

    The mtime is pinned to a fixed 2025 date, so the assertion names the exact
    timestamp instead of comparing the run against itself. A `fetched_at` stamped
    at read time would be today's date and would fail here, which is the point:
    this test is what explains why the byte-identity above holds.
    """
    urls = ASSIGNED_URLS[:3]
    bodies = fixture_bodies(random.Random(7), [canonical(url) for url in urls])
    sandbox.seed(urls, bodies, mtime=PINNED_MTIME)

    assert sandbox.run() == 0

    stamps = {line["fetched_at"] for line in sandbox.corpus_lines()}

    assert stamps == {PINNED_FETCHED_AT}
    # Spelled out separately: the derivation, not just the literal.
    assert stamps == {
        datetime.fromtimestamp(PINNED_MTIME, timezone.utc).isoformat(timespec="seconds")
    }
    assert not any(
        stamp.startswith(str(datetime.now(timezone.utc).year)) for stamp in stamps
    ), "fetched_at looks like it was stamped at read time rather than fetch time"


def test_cached_reruns_do_not_touch_the_cache(sandbox, stub_embedder):
    """Two cached runs leave every entry's bytes and mtime exactly as they were.

    Reads are pure, and that is load-bearing rather than incidental: a read that
    restamped an entry would move `fetched_at` and break Property 6 on the very
    next run. `write_cache()` is never reached because every URL hits, so the
    directory holds exactly one file per page and no `.tmp` leftovers.
    """
    urls = ASSIGNED_URLS[:4]
    bodies = fixture_bodies(random.Random(3), [canonical(url) for url in urls])
    sandbox.seed(urls, bodies)

    before = sandbox.cache_state()
    assert len(before) == len(urls)
    assert all(name.endswith(".html") for name in before)

    assert sandbox.run() == 0
    assert sandbox.run() == 0

    assert sandbox.cache_state() == before


def test_a_changed_cache_entry_changes_the_corpus(sandbox, stub_embedder):
    """Byte-identity tracks the cache, rather than being unconditional.

    The counterweight to every assertion above: if the corpus came out identical
    no matter what, the property would be measuring nothing. Rewriting one entry
    with different prose has to change `corpus.jsonl` — the `text`,
    `content_sha1`, and `token_estimate` of that page's chunks all derive from
    the body.
    """
    urls = ASSIGNED_URLS[:3]
    canonical_urls = [canonical(url) for url in urls]
    bodies = fixture_bodies(random.Random(11), canonical_urls)
    sandbox.seed(urls, bodies)

    assert sandbox.run() == 0
    first = sandbox.corpus.read_bytes()

    # A different body for one page, same mtime, so only the content changed.
    changed = canonical_urls[0]
    fetcher.write_cache(changed, prose_page(random.Random(99), "rewritten", 3))
    os.utime(fetcher.cache_path(changed), (PINNED_MTIME, PINNED_MTIME))

    assert sandbox.run() == 0

    assert sandbox.corpus.read_bytes() != first, (
        "the corpus did not change after a cache entry was rewritten, so the "
        "byte-identity assertions are not actually tracking the input"
    )


# --- Req 17.1: the corpus holds no vectors, so the embedder cannot break it ----

def test_corpus_survives_a_nondeterministic_embedder(sandbox, monkeypatch):
    """`corpus.jsonl` stays identical even when every embedding changes (Req 17.1).

    The corpus excludes embedding vectors, so the embedder is the one component
    whose reproducibility the corpus does not depend on. Run twice with an
    embedder that returns fresh random vectors and the two artifacts part ways:
    `vectors.npy` differs, `corpus.jsonl` does not.

    Which also isolates the failure mode. A real Bedrock model is deterministic
    for the same input, but if it ever were not, this is the whole blast radius —
    the vectors, not the citations.

    **Validates: Requirements 17.1**
    """
    drifting = DriftingEmbedder()
    monkeypatch.setattr(embedder, "discover_model", drifting.discover_model)
    monkeypatch.setattr(embedder, "resolved_model_id", drifting.resolved_model_id)
    monkeypatch.setattr(embedder, "embed_all", drifting.embed_all)

    urls = ASSIGNED_URLS[:4]
    bodies = fixture_bodies(random.Random(5), [canonical(url) for url in urls])
    sandbox.seed(urls, bodies)

    assert sandbox.run() == 0
    first = sandbox.snapshot()

    assert sandbox.run() == 0
    second = sandbox.snapshot()

    assert second["corpus.jsonl"] == first["corpus.jsonl"], (
        "corpus.jsonl changed when only the embeddings changed; the corpus is "
        "supposed to carry no vector data at all (Req 17.1)"
    )
    assert second["vectors.npy"] != first["vectors.npy"], (
        "the drifting embedder returned the same vectors twice, so this test is "
        "not exercising what it claims to"
    )

    # Req 17.1 directly: no line carries an embedding under any name.
    for line in sandbox.corpus_lines():
        assert sorted(line) == sorted(CORPUS_FIELDS)
        assert "vector" not in line and "embedding" not in line

    # Still a usable pair after each run: one vector row per corpus line.
    rows = np.load(str(sandbox.vectors), allow_pickle=False)
    assert rows.shape[0] == len(sandbox.corpus_lines())
    assert rows.dtype == np.float32
