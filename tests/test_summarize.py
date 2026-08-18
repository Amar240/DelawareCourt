"""Tests for `guardrails.summarize`: extractive shortening, never generation.

The central invariant every test here defends: this module may only re-emit
sentences that already exist in the input. The system makes zero
generative-LLM calls anywhere (the only ML component in the pipeline is the
Bedrock *embedding* model used for retrieval ranking), and response
shortening must not be the thing that quietly breaks that. See NOTES.md.
"""

from __future__ import annotations

import pytest

from guardrails.summarize import (
    MIN_SENTENCES_FOR_SUMMARY,
    contains_table,
    is_table_line,
    select_relevant_sentences,
    split_sentences,
    summarize_for_display,
)

_LONG_PROSE = "\n".join(
    [
        "Filing a Civil Case in Delaware",
        "Civil lawsuits are cases in which one party files against another party.",
        "The Justice of the Peace Court has jurisdiction over landlord tenant matters.",
        "You may contact the court at the number listed on the locations page.",
        "The Court of Common Pleas handles other civil claims up to a set amount.",
        "Additional resources are available through the Self-Help Center.",
        "The ADA coordinator can be reached for accommodation requests.",
        "Interpreters are available upon request in advance of a hearing.",
        "Forms may be obtained from the court clerk during business hours.",
    ]
)


# --- table detection mirrors the chunker -----------------------------------

@pytest.mark.parametrize(
    "line,expected",
    [
        ("| Type of Claim | Amount |", True),
        ("|---|---|", True),
        ("| single |", True),  # leading + trailing pipe already meets the rule
        ("| no closing pipe", False),  # one pipe only
        ("Filing fees are listed below.", False),
        ("|", False),
        ("", False),
    ],
)
def test_is_table_line_matches_chunker_rule(line, expected):
    """Mirrors ingest/chunker.py::_is_table_line. Three layers (chunker,
    this module, frontend lib/text.ts) must never disagree about what a
    table row is."""
    assert is_table_line(line) is expected


@pytest.mark.parametrize(
    "line",
    [
        "| Type of Claim | Amount |",
        "|---|---|",
        "| single |",
        "| no closing pipe",
        "plain text",
        "|",
        "",
        "   | padded | row |   ",
    ],
)
def test_table_rule_is_identical_to_the_chunkers(line):
    """Pins the equivalence directly rather than trusting two copies of a
    rule to stay in step. `ingest/` is read-only here, so this imports the
    chunker purely to compare against it — if the pipeline's definition of a
    table row ever changes, this fails loudly instead of the two layers
    silently disagreeing about where a fee table begins."""
    from ingest.chunker import _is_table_line as chunker_rule

    assert is_table_line(line) == chunker_rule(line)


def test_table_content_is_never_shortened():
    """A fee schedule IS the answer to a cost question — extracting prose
    around it would strand the numbers the user actually asked for."""
    text = (
        "Justice of the Peace Court Civil Fees\n"
        "| Claim | Fee |\n"
        "|---|---|\n"
        "| Debt Action | $45 |\n"
        "| Landlord Tenant | $45 |\n"
        "Additional fees may apply to service of process.\n"
        "Contact the court for the current schedule.\n"
        "Payment may be made by cash or money order."
    )
    assert contains_table(text)
    assert summarize_for_display("how much does it cost to file", text) == text


# --- passthrough guards -----------------------------------------------------

def test_short_text_is_returned_unchanged():
    text = "This is one sentence. This is the second."
    assert len(split_sentences(text)) < MIN_SENTENCES_FOR_SUMMARY
    assert summarize_for_display("anything", text) == text


@pytest.mark.parametrize("text", ["", "   ", None])
def test_empty_input_is_returned_unchanged(text):
    assert summarize_for_display("q", text) == text


def test_result_is_never_longer_than_the_original():
    """A "shortened" result that isn't shorter isn't worth the rewrite — the
    original is handed back so the text stays byte-identical to the corpus
    wherever shortening had no effect."""
    out = summarize_for_display("filing", _LONG_PROSE)
    assert len(out) <= len(_LONG_PROSE)


# --- the extractive guarantee ----------------------------------------------

def test_every_output_sentence_appears_verbatim_in_the_input():
    """The core guarantee: nothing is paraphrased, reworded, or generated."""
    out = summarize_for_display("landlord tenant jurisdiction", _LONG_PROSE)
    source = split_sentences(_LONG_PROSE)
    for sentence in split_sentences(out):
        assert sentence in source


def test_selection_preserves_original_document_order():
    """Reading sentences out of their source order is how an extract starts
    implying a procedure runs in an order the page never described."""
    selected = select_relevant_sentences(
        "landlord tenant court contact", _LONG_PROSE, min_n=2, max_n=4
    )
    source = split_sentences(_LONG_PROSE)

    # Duplicate-safe order check: walk the source once, consuming selections.
    position = 0
    for sentence in selected:
        position = source.index(sentence, position) + 1


def test_selection_surfaces_a_relevant_late_sentence():
    """Relevance must beat position — otherwise this is just truncation."""
    text = (
        "Alpha one.\nBeta two.\nGamma three.\nDelta four.\n"
        "Epsilon five.\nOmega landlord eviction rent escrow."
    )
    selected = select_relevant_sentences(
        "landlord eviction rent escrow", text, min_n=2, max_n=2
    )
    assert any("landlord" in s for s in selected)


def test_selection_falls_back_to_document_order_when_nothing_matches():
    """No query overlap at all still returns the opening sentences, which for
    a corpus chunk normally say what the page is about — never nothing."""
    selected = select_relevant_sentences(
        "zzzzz qqqqq nonexistent", _LONG_PROSE, min_n=2, max_n=3
    )
    source = split_sentences(_LONG_PROSE)
    assert selected == source[: len(selected)]


def test_respects_the_max_sentence_budget():
    """Spec section 19: approximately 2-6 short sentences."""
    selected = select_relevant_sentences("court", _LONG_PROSE, min_n=2, max_n=6)
    assert 2 <= len(selected) <= 6
