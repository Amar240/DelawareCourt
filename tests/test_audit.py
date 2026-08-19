"""Tests for `ingest.audit` — F3's corpus-health analysis.

Almost everything here runs against a small synthetic corpus written to tmp,
because assertions against the real 306-page corpus would be assertions about
Delaware's website rather than about this code, and they would go red the next
time anyone re-crawls.

The exception is the block at the bottom, which does run against the committed
corpus, and does so on purpose: `uncitable_chunks == 0` and
`contextual_prefix_pct == 100` are properties the chunker is supposed to
guarantee, and a regression in the chunker is exactly the thing no unit test on
a five-line fixture would catch.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from ingest import audit
from ingest.config import CORPUS_PATH, GLOSSARY_PATH


# --- fixtures ----------------------------------------------------------------

def _chunk(**kw):
    base = {
        "chunk_id": "p1-000", "page_id": "p1",
        "url": "https://courts.delaware.gov/help/a.aspx",
        "title": "Filing a Case", "heading": "", "court": "jp", "section": "help",
        "topic": "filing", "page_type": "content", "language": "en",
        "text": "Filing a Case\n\nTake the papers to the prothonotary.",
        "token_estimate": 12, "content_sha1": "x", "scraped_by": "amarnath",
        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    base.update(kw)
    return base


def _write_jsonl(path, records):
    with open(path, "w", encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(r) + "\n")
    return str(path)


@pytest.fixture
def corpus_file(tmp_path):
    old = (datetime.now(timezone.utc) - timedelta(days=400)).isoformat(timespec="seconds")
    return _write_jsonl(tmp_path / "corpus.jsonl", [
        _chunk(),
        _chunk(chunk_id="p1-001",
               text="Filing a Case\n\nThe prothonotary is in the courthouse.",
               token_estimate=10),
        _chunk(chunk_id="p2-000", page_id="p2", court="ccp",
               url="https://courts.delaware.gov/help/b.aspx",
               title="Interpreter Services", heading="Interpreter Services",
               text="Interpreter Services\n\nWe provide an interpreter on request.",
               token_estimate=9, fetched_at=old),
        _chunk(chunk_id="p3-000", page_id="p3", court="ccp",
               url="https://courts.delaware.gov/help/c.aspx",
               title="Fees", text="Fees\n\n| Civil filing | $75 |", token_estimate=8),
    ])


@pytest.fixture
def glossary_file(tmp_path):
    return _write_jsonl(tmp_path / "glossary.jsonl", [
        {"term": "Capias", "definition": "A writ ordering an arrest.",
         "source_url": "https://courts.delaware.gov/help/g.aspx"},
    ])


# --- loaders never raise ------------------------------------------------------

def test_a_missing_corpus_is_empty_not_an_error(tmp_path):
    assert audit.load_corpus(str(tmp_path / "nope.jsonl")) == []
    assert audit.load_glossary(str(tmp_path / "nope.jsonl")) == []
    assert audit.broken_links(str(tmp_path / "nope.csv")) == []


def test_malformed_corpus_lines_are_skipped_not_fatal(tmp_path):
    path = tmp_path / "corpus.jsonl"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(_chunk()) + "\n")
        fh.write("{ not json\n")
        fh.write("\n")
        fh.write("[1, 2, 3]\n")           # valid json, wrong shape
        fh.write(json.dumps(_chunk(chunk_id="p9-000", page_id="p9")) + "\n")
    assert len(audit.load_corpus(str(path))) == 2


def test_stats_on_an_empty_corpus_do_not_divide_by_zero(tmp_path):
    stats = audit.corpus_stats(path=str(tmp_path / "nope.jsonl"))
    assert stats["chunks"] == 0 and stats["mean_tokens"] is None


# --- what was indexed ---------------------------------------------------------

def test_corpus_stats_counts_pages_not_chunks(corpus_file):
    stats = audit.corpus_stats(path=corpus_file)
    assert stats["chunks"] == 4
    assert stats["pages"] == 3          # p1 contributes two chunks


def test_uncitable_chunks_are_counted(tmp_path):
    path = _write_jsonl(tmp_path / "c.jsonl", [_chunk(), _chunk(chunk_id="p4-000",
                                                              page_id="p4", url="")])
    assert audit.corpus_stats(path=path)["uncitable_chunks"] == 1


def test_facet_counts_are_pages_per_value_sorted_by_size(corpus_file):
    rows = audit.facet_counts("court", path=corpus_file)
    assert rows == [{"value": "ccp", "pages": 2}, {"value": "jp", "pages": 1}]


def test_stale_pages_lists_only_what_is_past_the_window(corpus_file):
    stale = audit.stale_pages(days=180, path=corpus_file)
    assert [s["title"] for s in stale] == ["Interpreter Services"]


def test_a_page_with_no_fetch_date_counts_as_stale(tmp_path):
    """Excluding the pages we know least about is the wrong way round for a
    staleness report."""
    path = _write_jsonl(tmp_path / "c.jsonl", [_chunk(fetched_at=""),
                                               _chunk(chunk_id="p5-000", page_id="p5",
                                                      fetched_at="not a date")])
    assert len(audit.stale_pages(days=180, path=path)) == 2


def test_broken_links_are_read_with_their_reason(tmp_path):
    path = tmp_path / "broken.csv"
    path.write_text('url,reason,timestamp\nhttps://x/y.aspx,"no longer available",2026-01-01T00:00:00+00:00\n')
    rows = audit.broken_links(str(path))
    assert rows == [{"url": "https://x/y.aspx", "reason": "no longer available",
                     "timestamp": "2026-01-01T00:00:00+00:00"}]


# --- do we explain the words we use ------------------------------------------

def test_a_term_used_but_never_explained_is_unexplained(corpus_file, glossary_file):
    r = audit.term_coverage("prothonotary", corpus_path=corpus_file,
                            glossary_path=glossary_file, min_pages=1)
    assert r["pages_mentioning"] == 1        # both chunks are the same page
    assert r["pages_titled"] == 0
    assert r["glossary_entry"] is False
    assert r["verdict"] == "unexplained"


def test_a_page_named_after_the_term_counts_as_explaining_it(corpus_file, glossary_file):
    """"Interpreter Services" explains what an interpreter is by being a page
    about interpreters, with no glossary entry involved."""
    r = audit.term_coverage("interpreter", corpus_path=corpus_file,
                            glossary_path=glossary_file, min_pages=1)
    assert r["pages_titled"] == 1 and r["verdict"] == "explained"


def test_a_glossary_entry_counts_as_explaining_it(corpus_file, glossary_file):
    r = audit.term_coverage("capias", corpus_path=corpus_file,
                            glossary_path=glossary_file, min_pages=1)
    assert r["glossary_entry"] is True and r["verdict"] == "explained"
    assert r["definition"].startswith("A writ")


def test_a_barely_used_term_is_rare_not_a_finding(corpus_file, glossary_file):
    """Nothing explains "replevin" here either, but one mention is not evidence
    that anyone is being sent looking for it."""
    r = audit.term_coverage("prothonotary", corpus_path=corpus_file,
                            glossary_path=glossary_file, min_pages=99)
    assert r["verdict"] == "rare"


def test_matching_is_word_boundary_not_substring(corpus_file, glossary_file):
    r = audit.term_coverage("file", corpus_path=corpus_file,
                            glossary_path=glossary_file, min_pages=1)
    assert r["pages_mentioning"] == 0, "'file' must not match 'Filing'"


def test_a_plural_in_a_title_still_counts_as_a_page_about_the_term(tmp_path, glossary_file):
    """The case that made this necessary: "Bail and Bail Bonds" is plainly a page
    about bonds, and a strict match reported "bond" as unexplained."""
    path = _write_jsonl(tmp_path / "c.jsonl", [
        _chunk(title="Bail and Bail Bonds", heading="Bail and Bail Bonds",
               text="Bail and Bail Bonds\n\nA bond is posted with the court."),
    ])
    r = audit.term_coverage("bond", corpus_path=path, glossary_path=glossary_file,
                            min_pages=1)
    assert r["pages_titled"] == 1 and r["verdict"] == "explained"


def test_an_empty_term_is_answered_not_crashed(corpus_file, glossary_file):
    r = audit.term_coverage("   ", corpus_path=corpus_file, glossary_path=glossary_file)
    assert r["pages_mentioning"] == 0 and r["verdict"] == "rare"


# --- the watchlist ------------------------------------------------------------

def test_watchlist_reports_only_the_unexplained_by_default(corpus_file, glossary_file):
    rows = audit.watchlist_gaps(corpus_path=corpus_file, glossary_path=glossary_file,
                                watchlist=("prothonotary", "interpreter", "capias"),
                                min_pages=1)
    assert [r["term"] for r in rows] == ["prothonotary"]


def test_watchlist_can_include_the_explained_terms_too(corpus_file, glossary_file):
    rows = audit.watchlist_gaps(corpus_path=corpus_file, glossary_path=glossary_file,
                                watchlist=("prothonotary", "interpreter", "capias"),
                                min_pages=1, include_explained=True)
    assert {r["term"]: r["verdict"] for r in rows} == {
        "prothonotary": "unexplained", "interpreter": "explained",
        "capias": "explained",
    }


def test_a_phrase_is_not_shadowed_by_its_shortest_component(tmp_path, glossary_file):
    """Alternation order is load-bearing: `re` takes the first alternative that
    matches, so "chancery" listed before "court of chancery" would swallow every
    occurrence of the phrase and the phrase's count would silently read zero."""
    path = _write_jsonl(tmp_path / "c.jsonl", [
        _chunk(title="Appeals", heading="",
               text="Appeals\n\nFile in the Court of Chancery."),
    ])
    rows = audit.watchlist_gaps(corpus_path=path, glossary_path=glossary_file,
                                watchlist=("chancery", "court of chancery"),
                                min_pages=1, include_explained=True)
    counts = {r["term"]: r["pages_mentioning"] for r in rows}
    assert counts["court of chancery"] == 1
    assert counts["chancery"] == 0, "the phrase should have consumed the match"


def test_watchlist_agrees_with_term_coverage(corpus_file, glossary_file):
    """The fast path and the slow path must not disagree. `watchlist_gaps()` uses
    one combined regex for speed; `term_coverage()` uses one regex per term. A
    divergence would mean the dashboard's list and its detail view tell different
    stories about the same word."""
    terms = ("prothonotary", "interpreter", "capias")
    fast = {r["term"]: r for r in
            audit.watchlist_gaps(corpus_path=corpus_file, glossary_path=glossary_file,
                                 watchlist=terms, min_pages=1, include_explained=True)}
    for t in terms:
        slow = audit.term_coverage(t, corpus_path=corpus_file,
                                   glossary_path=glossary_file, min_pages=1)
        assert fast[t]["pages_mentioning"] == slow["pages_mentioning"], t
        assert fast[t]["pages_titled"] == slow["pages_titled"], t
        assert fast[t]["verdict"] == slow["verdict"], t


def test_an_empty_watchlist_is_empty_not_an_error(corpus_file, glossary_file):
    assert audit.watchlist_gaps(corpus_path=corpus_file, glossary_path=glossary_file,
                                watchlist=()) == []


# --- one call for the dashboard ----------------------------------------------

def test_content_health_returns_every_panel(corpus_file, glossary_file, tmp_path):
    broken = tmp_path / "broken.csv"
    broken.write_text("url,reason,timestamp\n")
    health = audit.content_health(corpus_path=corpus_file, glossary_path=glossary_file,
                                  broken_path=str(broken))
    assert set(health) >= {"stats", "by_court", "by_section", "by_page_type",
                           "broken_links", "stale_pages", "watchlist_gaps"}
    assert health["stats"]["glossary_entries"] == 1


# --- against the corpus that actually ships ----------------------------------

@pytest.mark.skipif(not os.path.isfile(CORPUS_PATH), reason="corpus not built")
def test_the_shipped_corpus_holds_the_chunker_guarantees():
    """Not a test of `audit`, a test of the artifact `audit` reports on.

    Every chunk must be citable, and every chunk must carry its page title so
    the embedder saw it in context. Both were true at 306 pages / 732 chunks;
    either one dropping means the chunker changed and the retrieval quality
    changed with it.
    """
    stats = audit.corpus_stats(path=CORPUS_PATH)
    assert stats["pages"] > 250
    assert stats["uncitable_chunks"] == 0
    assert stats["contextual_prefix_pct"] == 100.0


@pytest.mark.skipif(not (os.path.isfile(CORPUS_PATH) and os.path.isfile(GLOSSARY_PATH)),
                    reason="corpus not built")
def test_the_watchlist_scan_is_fast_enough_for_a_page_load():
    """The naive implementation ran one regex pass per term and took about two
    and a half seconds on this corpus. The combined-alternation version is the
    reason this endpoint can be called on every dashboard load."""
    import time

    corpus, glossary = audit.load_corpus(), audit.load_glossary()
    start = time.perf_counter()
    audit.watchlist_gaps(corpus=corpus, glossary=glossary)
    assert time.perf_counter() - start < 1.5
