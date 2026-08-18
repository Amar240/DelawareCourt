"""End-to-end property test for soft-404 exclusion (Req 6.2, 7.3, 17.6).

**Property 2: Soft-404 Exclusion**

**Validates: Requirements 6.2, 7.3, 17.6**

No chunk derived from a page detected as a soft-404 appears in `corpus.jsonl`,
and every soft-404 appears in `broken_links.csv`.

The unit tests in `tests/test_soft404.py` already pin the detector and the
`FetchResult` it produces. What they cannot show is that the *whole pipeline*
honours the verdict: detection happens in the fetcher, exclusion is enforced by
the extractor skipping non-`ok` results, and the broken-links row is written four
phases later by the reporter. Property 2 is a statement about the two artifacts
on disk, so it is checked here by driving `ingest.__main__.main()` and reading the
files it wrote.

The run is hermetic in four ways, all of which are also assertions:

- **No network.** The cache is pre-populated in `tmp_path` and the run is driven
  with `--use-cache`, so `requests.get` is replaced by a double that fails the
  test if anything calls it (Req 16.3).
- **No AWS.** `embedder.discover_model` and `embedder.embed_all` are replaced
  with deterministic stand-ins. The embedder has its own unit tests; what matters
  here is that a vector exists for every chunk that reached the store, so the
  corpus is written rather than emptied by a failed embed phase.
- **No live citation check.** `verifier.check_citation` is stubbed, which also
  yields a useful extra witness: the URLs the verifier sampled must never include
  the soft-404 page, because it has no chunks to sample.
- **Nothing written into `data/`.** Every artifact path on `ingest.__main__` and
  `fetcher.CACHE_DIR` is redirected into `tmp_path`. The only real file read is
  `data/assigned_urls.txt`, read-only, to confirm the fixture URLs are still
  assigned ones.

Generation is seeded in the style of `tests/test_fetcher.py`: each seed varies how
many healthy pages the run has, which of them is the dead one, which of the three
contract markers fires, and the page slugs, so the property is checked against a
different corpus shape every time rather than one hand-picked arrangement.
"""

import csv
import json
import random

import numpy as np
import pytest

from ingest import embedder, extractor, fetcher, verifier
from ingest import __main__ as cli
from ingest.config import SCRAPED_BY, SOFT_404_MARKERS
from ingest.models import page_id_for
from ingest.store import load_corpus_and_vectors

# Real URLs from `data/assigned_urls.txt`, all on the production host so no
# rewrite is involved, and none of them a glossary page — glossary parsing is a
# separate concern with its own tests, and a fixture body carrying no `Term -
# definition` pairs would only add a warning to every run here.
PROD_URLS = [
    "https://courts.delaware.gov/help/fees/jpfees.aspx",
    "https://courts.delaware.gov/help/fees/ccpfees.aspx",
    "https://courts.delaware.gov/help/judgments/jp-defaultjudg.aspx",
    "https://courts.delaware.gov/help/proceedings/jp_faqs.aspx",
    "https://courts.delaware.gov/help/proceedings/family.aspx",
    "https://courts.delaware.gov/help/proceedings/supreme.aspx",
]

# Dimension of the stub embeddings. Any fixed width works; what the store cares
# about is that every row has the same one.
STUB_VECTOR_DIM = 8

STUB_MODEL_ID = "test.stub-embed-model-v1"

BROKEN_LINKS_HEADER = ["url", "reason", "timestamp"]


# --- Fixture HTML -------------------------------------------------------------

def page_html(slug: str) -> str:
    """A plausible live court help page, unique per `slug`.

    Long enough to clear the 250-character suspect threshold and to survive
    trafilatura's extraction, with a fee table and a `$` amount because that is
    what the real high-value pages look like. Deliberately contains no soft-404
    marker and no near-miss phrasing, so a page that ends up excluded was
    excluded by a real bug rather than by the fixture.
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
       what the filing fee is. Court staff review your paperwork for completeness
       before it is accepted, not for accuracy, so read every question carefully
       and answer all of them before you come in.</p>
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


def soft_404_html(marker: str) -> str:
    """A dead page carrying exactly one contract marker.

    Exactly one matters: `is_soft_404()` returns the *first* marker in config
    order, so a body with two of them would make the expected
    `broken_links.csv` reason depend on config ordering rather than on the marker
    this fixture chose. The surrounding furniture is the real thing — a live
    soft-404 on this site answers HTTP 200 with a title, a heading, and a
    navigation block, which is precisely why the status code cannot be trusted
    (contract §3).
    """
    return f"""<!DOCTYPE html>
<html lang="en">
<head><title>Page Not Found - Delaware Courts</title></head>
<body>
  <nav id="mainmenu"><a href="/">Home</a><a href="/help/">Help &amp; Support</a></nav>
  <div id="content">
    <h1>We are sorry</h1>
    <p>{marker.capitalize()}.</p>
    <p>Use the menu above or the search box to continue.</p>
  </div>
  <footer><p>&copy; Delaware Courts.</p></footer>
</body>
</html>
"""


# --- Test doubles -------------------------------------------------------------

class NoNetwork:
    """Replacement for `requests.get` that fails the test if anything is fetched.

    Stronger than counting calls after the fact: a fully cached run provably
    issues nothing, robots.txt included (Req 16.3).
    """

    def __init__(self):
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append(url)
        raise AssertionError(
            f"outbound request to {url!r} during a fully cached run; this test "
            f"must never touch the network"
        )


class EmbedderStub:
    """Deterministic stand-in for the two Bedrock entry points the CLI calls.

    `embed_all` derives each vector from the chunk's own `content_sha1`, so the
    same chunk always gets the same embedding and a re-run produces the same
    `vectors.npy`. Every chunk succeeds: a `None` slot would drop a chunk from
    the corpus for a reason that has nothing to do with soft-404 exclusion.
    """

    def __init__(self):
        self.model_calls = 0
        self.embedded_chunk_ids = []

    def discover_model(self, client=None):
        self.model_calls += 1
        return STUB_MODEL_ID

    def embed_all(self, chunks, model_id, concurrency=8, ctx=None, client=None):
        assert model_id == STUB_MODEL_ID, f"unexpected model id {model_id!r}"
        vectors = []
        for chunk in chunks:
            self.embedded_chunk_ids.append(chunk.chunk_id)
            seed = int(chunk.content_sha1[:8], 16)
            vectors.append(
                [float((seed >> (4 * i)) & 0xF) + 1.0 for i in range(STUB_VECTOR_DIM)]
            )
        return vectors


class CitationStub:
    """Replacement for `verifier.check_citation`: records the URL, never fetches.

    Returning None means "this citation resolves", so the spot check passes
    without a request. The recorded URLs are an independent witness that the
    corpus the verifier sampled holds no soft-404 page.
    """

    def __init__(self):
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        return None


class Artifacts:
    """The five output paths for one run, all inside `tmp_path`."""

    def __init__(self, root):
        self.root = root
        self.corpus = root / "corpus.jsonl"
        self.vectors = root / "vectors.npy"
        self.glossary = root / "glossary.jsonl"
        self.broken_links = root / "broken_links.csv"
        self.report = root / "ingest_report.md"
        self.url_list = root / "assigned_urls.txt"

    def corpus_lines(self):
        """The corpus as a list of dicts, in file order."""
        with open(self.corpus, "r", encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def broken_rows(self):
        """`broken_links.csv` as `(header, rows)`."""
        with open(self.broken_links, "r", encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle))
        return rows[0], rows[1:]


# --- Fixtures -----------------------------------------------------------------

@pytest.fixture(autouse=True)
def reset_fetcher_state():
    """Clear the fetcher's module-level state around every test.

    `_robots_parser` is memoised for the whole process, so a parser left behind
    by another test would make the "zero outbound requests" assertion pass for
    the wrong reason. `_last_court_request` would likewise carry a timestamp into
    the next test.
    """
    fetcher._last_court_request = None
    fetcher._robots_parser = None
    yield
    fetcher._last_court_request = None
    fetcher._robots_parser = None


def run_pipeline(monkeypatch, tmp_path, urls, bodies, argv=("--use-cache",)):
    """Drive the real CLI over a fixture cache; return everything worth asserting.

    Redirects each artifact path *on `ingest.__main__`* rather than on
    `ingest.config`: `__main__` imports them as module-level names and reads them
    inside `_run()`, so rebinding them here is what a run actually consults.
    `fetcher.CACHE_DIR` is read inside `cache_path()` at call time, so rebinding
    it redirects every cache operation the same way.

    Returns `(exit_code, artifacts, blocked, stub, citations)`.
    """
    artifacts = Artifacts(tmp_path / "out")
    artifacts.root.mkdir(parents=True, exist_ok=True)
    artifacts.url_list.write_text("\n".join(urls) + "\n", encoding="utf-8")

    monkeypatch.setattr(fetcher, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(cli, "URL_LIST_PATH", str(artifacts.url_list))
    monkeypatch.setattr(cli, "CORPUS_PATH", str(artifacts.corpus))
    monkeypatch.setattr(cli, "VECTORS_PATH", str(artifacts.vectors))
    monkeypatch.setattr(cli, "GLOSSARY_PATH", str(artifacts.glossary))
    monkeypatch.setattr(cli, "BROKEN_LINKS_PATH", str(artifacts.broken_links))
    monkeypatch.setattr(cli, "REPORT_PATH", str(artifacts.report))

    # The fixture cache: this is what makes the run offline.
    for url, html in bodies.items():
        assert fetcher.write_cache(url, html) is True
        assert fetcher.has_cache(url)

    blocked = NoNetwork()
    monkeypatch.setattr(fetcher.requests, "get", blocked)

    stub = EmbedderStub()
    monkeypatch.setattr(embedder, "discover_model", stub.discover_model)
    monkeypatch.setattr(embedder, "embed_all", stub.embed_all)

    citations = CitationStub()
    monkeypatch.setattr(verifier, "check_citation", citations)

    exit_code = cli.main(list(argv))

    return exit_code, artifacts, blocked, stub, citations


def build_fixture(rng, seed):
    """One randomised run shape: `(urls, bodies, dead_url, marker)`.

    Varies the number of healthy pages, which URL is the dead one and where it
    sits in the list (first, last, or in the middle — a dead page at position 0
    is the case most likely to break an "index the first result" bug), which
    marker fires, and the page slugs.
    """
    marker = rng.choice(SOFT_404_MARKERS)
    count = rng.randint(2, len(PROD_URLS))
    urls = rng.sample(PROD_URLS, count)
    dead_url = urls[rng.randrange(count)]

    bodies = {}
    for index, url in enumerate(urls):
        if url == dead_url:
            bodies[url] = soft_404_html(marker)
        else:
            bodies[url] = page_html(f"topic-{index}-{seed}")

    return urls, bodies, dead_url, marker


# --- Guard: the fixture URLs are real assigned URLs ---------------------------

def test_fixture_urls_are_all_in_the_assigned_list():
    """Every fixture URL is still in `data/assigned_urls.txt` (read-only).

    The property is about the pipeline's behaviour on the pages it was actually
    given, so the fixtures use real assigned URLs — a fee page, a judgments page,
    an FAQ page, court landing pages. If the list changes upstream this says so
    rather than leaving the test quietly hypothetical.
    """
    with open("data/assigned_urls.txt", "r", encoding="utf-8") as handle:
        assigned = {line.strip() for line in handle if line.strip()}

    assert set(PROD_URLS) <= assigned


def test_fixture_bodies_carry_exactly_the_intended_marker():
    """Each dead-page fixture matches one marker and each live one matches none.

    Without this the property could pass vacuously: a healthy fixture that
    happened to contain a marker would be excluded for the "right" reason while
    proving nothing, and a dead fixture containing two markers would make the
    expected `broken_links.csv` reason ambiguous.
    """
    for marker in SOFT_404_MARKERS:
        body = soft_404_html(marker)
        assert fetcher.is_soft_404(body) == marker
        others = [other for other in SOFT_404_MARKERS if other != marker]
        assert all(other not in body.lower() for other in others)

    assert fetcher.is_soft_404(page_html("small claims")) is None


# --- Property 2: Soft-404 Exclusion ------------------------------------------

@pytest.mark.parametrize("seed", range(12))
def test_property_soft_404_exclusion(seed, monkeypatch, tmp_path):
    """A soft-404 page reaches `broken_links.csv` and never reaches the corpus.

    Each seed drives a full nine-phase run over a fixture cache in which exactly
    one page is a soft-404, then checks the two artifacts on disk:

    - no corpus line carries the dead URL, its `page_id`, or any of its text
      (Req 6.2, 17.6)
    - the dead URL is a row in `broken_links.csv` with reason
      `soft-404: <matched marker>` and an ISO 8601 UTC timestamp (Req 7.3)
    - every healthy page did produce chunks, so exclusion was targeted rather
      than a run that indexed nothing

    **Validates: Requirements 6.2, 7.3, 17.6**
    """
    rng = random.Random(seed)
    urls, bodies, dead_url, marker = build_fixture(rng, seed)
    healthy = [url for url in urls if url != dead_url]

    exit_code, artifacts, blocked, stub, citations = run_pipeline(
        monkeypatch, tmp_path, urls, bodies
    )

    # A soft-404 is recoverable: the run completes and reports it (Req 6.2, 21.2).
    assert exit_code == 0, f"seed {seed}: the run failed with exit {exit_code}"
    assert blocked.calls == [], "the cached run made an outbound request"

    # --- Req 6.2, 17.6: nothing from the dead page is in the corpus -----------
    lines = artifacts.corpus_lines()
    assert lines, f"seed {seed}: the corpus is empty, so exclusion proves nothing"

    dead_page_id = page_id_for(dead_url)
    for line in lines:
        assert line["url"] != dead_url, (
            f"seed {seed}: chunk {line['chunk_id']} cites the soft-404 page "
            f"{dead_url} (Req 6.2, 17.6)"
        )
        assert line["page_id"] != dead_page_id, (
            f"seed {seed}: chunk {line['chunk_id']} was derived from the "
            f"soft-404 page {dead_url} (Req 17.6)"
        )

    # The dead page's own wording must not have leaked in through any field.
    corpus_text = artifacts.corpus.read_text(encoding="utf-8").lower()
    assert dead_url.lower() not in corpus_text
    assert marker not in corpus_text
    assert "we are sorry" not in corpus_text

    # --- The complement: exclusion was targeted, not wholesale ----------------
    indexed = {line["url"] for line in lines}
    assert indexed == set(healthy), (
        f"seed {seed}: expected chunks from {sorted(healthy)}, got "
        f"{sorted(indexed)}"
    )
    for line in lines:
        assert line["url"] and line["title"], "Property 1 violated in passing"
        assert line["text"].strip()
        assert line["scraped_by"] == SCRAPED_BY

    # --- Req 7.3: the dead URL is in broken_links.csv -------------------------
    header, rows = artifacts.broken_rows()
    assert header == BROKEN_LINKS_HEADER
    assert len(rows) == 1, f"seed {seed}: expected one broken row, got {rows}"

    row_url, reason, timestamp = rows[0]
    assert row_url == dead_url
    assert reason == f"soft-404: {marker}", (
        f"seed {seed}: Req 7.3 asks for 'soft-404: <matched marker>', got "
        f"{reason!r}"
    )
    # ISO 8601 UTC to the second, so rows are comparable across operators.
    assert timestamp.endswith("+00:00")
    assert len(timestamp) == len("2026-08-17T18:49:14+00:00")

    # No healthy URL was reported as broken.
    assert all(url not in {row[0] for row in rows} for url in healthy)

    # --- Row alignment survives the exclusion (Req 17.3, 17.4) ---------------
    loaded, vectors = load_corpus_and_vectors(
        str(artifacts.corpus), str(artifacts.vectors)
    )
    assert len(loaded) == len(lines)
    assert vectors.shape == (len(lines), STUB_VECTOR_DIM)
    assert np.all(np.isfinite(vectors))
    assert stub.embedded_chunk_ids == [line["chunk_id"] for line in lines]

    # --- The verifier never sampled the dead page ----------------------------
    assert citations.urls, "the verifier sampled nothing"
    assert dead_url not in citations.urls
    assert set(citations.urls) <= set(healthy)

    # --- The report accounts for it (Req 19.2) -------------------------------
    report = artifacts.report.read_text(encoding="utf-8")
    assert "| Soft-404s | 1 |" in report
    assert f"| Pages attempted | {len(urls)} |" in report
    assert f"| Pages indexed | {len(healthy)} |" in report

    # The glossary artifact always exists, empty here (Req 11.4).
    assert artifacts.glossary.is_file()


# --- The control case: no soft-404, nothing excluded --------------------------

def test_a_run_with_no_soft_404_indexes_every_page(monkeypatch, tmp_path):
    """Every page is indexed and `broken_links.csv` holds only its header (Req 7.1).

    The other half of the property. Without this a pipeline that excluded pages
    for some unrelated reason — or one that wrote a broken-links row for every
    URL — would satisfy every assertion above.
    """
    urls = list(PROD_URLS)
    bodies = {url: page_html(f"clean-{index}") for index, url in enumerate(urls)}

    exit_code, artifacts, blocked, _stub, _citations = run_pipeline(
        monkeypatch, tmp_path, urls, bodies
    )

    assert exit_code == 0
    assert blocked.calls == []

    header, rows = artifacts.broken_rows()
    assert header == BROKEN_LINKS_HEADER
    assert rows == []

    indexed = {line["url"] for line in artifacts.corpus_lines()}
    assert indexed == set(urls)


def test_every_page_soft_404_yields_an_empty_corpus_and_a_full_report(
    monkeypatch, tmp_path
):
    """When every page is dead the run still succeeds with empty artifacts.

    The degenerate end of Property 2, and the case most likely to crash rather
    than exclude: there is nothing to chunk, so the embed phase is skipped
    entirely (no Bedrock call at all), the corpus is written with zero lines, and
    `vectors.npy` still has to load as a 2-D array so the alignment check has
    like to compare with like.
    """
    urls = PROD_URLS[:3]
    marker = SOFT_404_MARKERS[0]
    bodies = {url: soft_404_html(marker) for url in urls}

    exit_code, artifacts, blocked, stub, citations = run_pipeline(
        monkeypatch, tmp_path, urls, bodies
    )

    assert exit_code == 0
    assert blocked.calls == []
    # Nothing to embed means no model discovery either.
    assert stub.model_calls == 0
    assert stub.embedded_chunk_ids == []
    assert citations.urls == []

    assert artifacts.corpus_lines() == []
    loaded, vectors = load_corpus_and_vectors(
        str(artifacts.corpus), str(artifacts.vectors)
    )
    assert loaded == []
    assert vectors.shape[0] == 0

    _header, rows = artifacts.broken_rows()
    assert sorted(row[0] for row in rows) == sorted(urls)
    assert all(row[1] == f"soft-404: {marker}" for row in rows)

    report = artifacts.report.read_text(encoding="utf-8")
    assert f"| Soft-404s | {len(urls)} |" in report
    assert "| Pages indexed | 0 |" in report


# --- Req 6.2 at the seam: the extractor is never handed a dead body ----------

@pytest.mark.parametrize("marker", SOFT_404_MARKERS)
def test_the_extractor_never_receives_a_soft_404_body(marker, monkeypatch, tmp_path):
    """`extract_all` is called with the dead result present but its body gone.

    Req 6.2 is enforced in two places at once, and this pins both: the fetcher
    drops the HTML at the point of detection (`html=None`), and the extractor
    skips any result whose status is not `ok`. The dead result still has to be
    *present* in the fetch output, because the reporter counts attempted pages
    from it.
    """
    urls = PROD_URLS[:3]
    dead_url = urls[1]
    bodies = {
        url: (soft_404_html(marker) if url == dead_url else page_html(f"seam-{index}"))
        for index, url in enumerate(urls)
    }

    seen = {}
    real_extract_all = extractor.extract_all

    def spy(fetch_results, *args, **kwargs):
        seen["results"] = list(fetch_results)
        return real_extract_all(fetch_results, *args, **kwargs)

    monkeypatch.setattr(extractor, "extract_all", spy)

    exit_code, artifacts, _blocked, _stub, _citations = run_pipeline(
        monkeypatch, tmp_path, urls, bodies
    )

    assert exit_code == 0

    results = seen["results"]
    assert [result.canonical_url for result in results] == urls

    dead = next(result for result in results if result.canonical_url == dead_url)
    assert dead.status == "soft_404"
    assert dead.html is None, "the dead body reached the extractor (Req 6.2)"
    assert dead.failure_reason == marker
    assert all(
        result.html for result in results if result.canonical_url != dead_url
    )

    assert dead_url not in {line["url"] for line in artifacts.corpus_lines()}
