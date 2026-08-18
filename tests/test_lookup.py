"""Tests for `ingest.lookup`: exact glossary lookup with a retrieval fallback.

Runs against the real `data/glossary.jsonl`, `data/corpus.jsonl`, and
`data/vectors.npy` shipped in the repo — the task this module exists for
("what does PFA mean" should not score MISDEMEANOR) is a claim about this
specific corpus, so the regression test is against that corpus, not a
synthetic fixture.

No test talks to Bedrock or AWS. Every test that reaches the retrieval branch
of `answer()` supplies its own `model_id` and monkeypatches
`embedder.embed_one_with_backoff`, so `embedder.discover_model()` /
`embedder.runtime_client()` are never called. Retrieval tests that need a real
citation reuse an actual row of `data/vectors.npy` as the "query embedding" —
a self-match scores ~1.0, which both proves the real `store.search` cosine
path runs unmocked and pins the result to a real, checkable citation URL.
"""

import json

import numpy as np
import pytest

from ingest import embedder, lookup, store
from ingest.config import CORPUS_PATH, GLOSSARY_PATH, VECTORS_PATH


# --- Fixtures against the real corpus -----------------------------------------

def _corpus_lines():
    with open(CORPUS_PATH, "r", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle]


def _row_index_for_url(url: str) -> int:
    for index, line in enumerate(_corpus_lines()):
        if line["url"] == url:
            return index
    raise AssertionError(f"no corpus row for {url!r}")


def _real_vector(row_index: int) -> list:
    """The stored embedding for `row_index`, usable as a self-matching query."""
    vectors = np.load(VECTORS_PATH)
    return vectors[row_index].tolist()


SMALL_CLAIMS_FEE_URL = "https://courts.delaware.gov/help/fees/jpfees.aspx"
PROTHONOTARY_URL = "https://courts.delaware.gov/help/proceedings/superior.aspx"


# --- lookup_term: PFA reachable through every question form --------------------

@pytest.mark.parametrize(
    "query",
    [
        "what does PFA mean",
        "PFA",
        "what is a PFA order",
        "protection from abuse",
    ],
)
def test_lookup_term_resolves_pfa_variants(query):
    entries = lookup.lookup_term(query)
    assert entries, f"{query!r} should resolve to the PFA glossary entry"
    assert all(entry.court == "family" for entry in entries)
    assert any("abus" in entry.definition.lower() for entry in entries)
    assert all(entry.source_url for entry in entries)


# --- lookup_term: other real glossary terms -------------------------------------

def test_lookup_term_resolves_prothonotary_question_but_glossary_has_no_entry():
    # "prothonotary" never appears in data/glossary.jsonl — it's a court office
    # named in prose pages, not defined on any of the three glossary pages — so
    # the correct behavior for lookup_term itself is a miss. answer() picking
    # this up via retrieval is covered separately below.
    assert lookup.lookup_term("what is a prothonotary") == []


def test_lookup_term_resolves_arraignment():
    entries = lookup.lookup_term("define arraignment")
    assert entries
    assert all(e.term.lower() == "arraignment" for e in entries)


def test_lookup_term_resolves_affidavit():
    entries = lookup.lookup_term("what does affidavit mean")
    assert entries
    assert all(e.term.lower() == "affidavit" for e in entries)


def test_lookup_term_multi_court_term_returns_all_variants_labeled_by_court():
    entries = lookup.lookup_term("what does affidavit mean")
    courts = {entry.court for entry in entries}
    assert courts == {"ccp", "family", "jp"}, courts

    response = lookup.answer("what does affidavit mean")
    assert response["mode"] == "definition"
    assert {c["court"] for c in response["citations"]} == {"ccp", "family", "jp"}


# --- lookup_term: exact match only, near-misses stay misses --------------------

@pytest.mark.parametrize("query", ["PFAA", "prothonotry"])
def test_lookup_term_misses_near_matches(query):
    assert lookup.lookup_term(query) == []


def test_lookup_term_empty_query_misses():
    assert lookup.lookup_term("") == []
    assert lookup.lookup_term("   ") == []


# --- answer(): definition mode --------------------------------------------------

def test_answer_definition_mode_has_citation_and_no_confidence():
    response = lookup.answer("what does PFA mean")
    assert response["mode"] == "definition"
    assert "abus" in response["text"].lower()
    assert response["confidence"] is None
    assert response["citations"]
    for citation in response["citations"]:
        assert citation["url"]
        assert citation["court"] == "family"


# --- answer(): retrieval mode, against real corpus/vectors ---------------------

def test_answer_retrieval_resolves_small_claims_filing_cost(monkeypatch):
    row = _row_index_for_url(SMALL_CLAIMS_FEE_URL)
    monkeypatch.setattr(
        embedder,
        "embed_one_with_backoff",
        lambda text, model_id, **kwargs: _real_vector(row),
    )

    response = lookup.answer(
        "how much does it cost to file a small claim", model_id="test-model"
    )

    assert response["mode"] == "retrieval"
    assert response["citations"], "retrieval must attach a citation"
    citation = response["citations"][0]
    assert citation["url"] == SMALL_CLAIMS_FEE_URL
    assert citation["court"] == "jp"
    assert response["confidence"] > lookup.SCORE_THRESHOLD
    assert "$" in response["text"]


def test_answer_retrieval_resolves_prothonotary_question(monkeypatch):
    # Not a glossary entry (see test above), so this exercises the fallback
    # path end to end: lookup_term misses, embed_one_with_backoff is called,
    # and the real store.search cosine ranking (unmocked) returns the row.
    row = _row_index_for_url(PROTHONOTARY_URL)
    monkeypatch.setattr(
        embedder,
        "embed_one_with_backoff",
        lambda text, model_id, **kwargs: _real_vector(row),
    )

    response = lookup.answer("what is a prothonotary", model_id="test-model")

    assert response["mode"] == "retrieval"
    assert response["citations"][0]["url"] == PROTHONOTARY_URL
    assert response["confidence"] > lookup.SCORE_THRESHOLD


# --- answer(): abstain ----------------------------------------------------------

@pytest.mark.parametrize(
    "query",
    ["what is the capital of France", "should I sue my landlord"],
)
def test_answer_abstains_on_out_of_scope_or_unscored_questions(monkeypatch, query):
    assert lookup.lookup_term(query) == []  # not a glossary hit to begin with

    monkeypatch.setattr(
        embedder, "embed_one_with_backoff", lambda text, model_id, **kwargs: [1.0, 0.0]
    )
    # Force a below-threshold top score regardless of the real corpus content,
    # so this test asserts the threshold logic rather than corpus geometry.
    monkeypatch.setattr(store, "search", lambda *args, **kwargs: [(0, 0.1)])

    response = lookup.answer(query, model_id="test-model")

    assert response["mode"] == "abstain"
    assert response["citations"] == []
    assert response["confidence"] is None
    assert response["text"]


def test_answer_abstains_when_store_search_finds_nothing(monkeypatch):
    monkeypatch.setattr(
        embedder, "embed_one_with_backoff", lambda text, model_id, **kwargs: [1.0, 0.0]
    )
    monkeypatch.setattr(store, "search", lambda *args, **kwargs: [])

    response = lookup.answer("some totally unrelated question", model_id="test-model")
    assert response["mode"] == "abstain"


# --- Defensive: zero-norm query embedding --------------------------------------

def test_answer_abstains_on_zero_norm_query_without_warning(monkeypatch, recwarn):
    dimension = int(np.load(VECTORS_PATH).shape[1])
    monkeypatch.setattr(
        embedder,
        "embed_one_with_backoff",
        lambda text, model_id, **kwargs: [0.0] * dimension,
    )

    def _fail_if_called(*args, **kwargs):
        raise AssertionError("store.search must not be called for a zero-norm query")

    monkeypatch.setattr(store, "search", _fail_if_called)

    response = lookup.answer("zzzzzzzzzz not a real term", model_id="test-model")

    assert response["mode"] == "abstain"
    assert not any(
        issubclass(warning.category, RuntimeWarning) for warning in recwarn.list
    )


# --- Every citation carries a real, non-empty url -------------------------------

@pytest.mark.parametrize(
    "query",
    ["what does PFA mean", "define arraignment", "what does affidavit mean"],
)
def test_definition_citations_always_have_a_url(query):
    response = lookup.answer(query)
    assert response["citations"]
    for citation in response["citations"]:
        assert citation["url"].startswith("http")


# --- CLI -------------------------------------------------------------------------

def test_cli_prints_mode_answer_and_citation(capsys):
    exit_code = lookup.main(["what does PFA mean"])
    out = capsys.readouterr().out

    assert exit_code == 0
    assert "mode: definition" in out
    assert "courts.delaware.gov" in out


def test_cli_requires_a_query(capsys):
    exit_code = lookup.main([])
    assert exit_code == 2
    assert "usage" in capsys.readouterr().err.lower()


# --- Question framing / normalization internals ---------------------------------

@pytest.mark.parametrize(
    "query,expected",
    [
        ("what does PFA mean", "PFA"),
        ("what does PFA mean?", "PFA"),
        ("what is a prothonotary", "prothonotary"),
        ("what is an affidavit", "affidavit"),
        ("what's a PFA", "a PFA"),
        ("define arraignment", "arraignment"),
        ("definition of affidavit", "affidavit"),
        ("PFA meaning", "PFA"),
        ("PFA", "PFA"),
    ],
)
def test_strip_question_framing(query, expected):
    assert lookup.strip_question_framing(query) == expected


def test_normalize_term_strips_punctuation_and_collapses_whitespace():
    assert lookup.normalize_term("  PFA   Order! ") == "pfa order"


def test_index_keys_cover_acronym_and_expansion_without_shared_suffix():
    keys = lookup._index_keys("PFA ORDER (PROTECTION FROM ABUSE ORDER)")
    assert "pfa order" in keys
    assert "protection from abuse order" in keys
    assert "pfa" in keys
    assert "protection from abuse" in keys
