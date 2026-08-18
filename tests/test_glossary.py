"""Unit tests for `ingest.glossary` (Req 11.1, 11.2, 11.3).

The fixtures mirror the two markup forms the live pages actually use: the
dash form from the Justice of the Peace glossary (`<strong>Term</strong> - def`)
and the colon form from the Court of Common Pleas and Family Court glossaries
(`<strong>TERM:</strong> def`). Both fixtures deliberately contain definitions
with a further ` - ` inside them, because the contract's §5 text form splits on
the **first** separator only and that is the easiest guarantee to break.
"""

import pytest

from ingest.glossary import ZERO_PAIRS_WARNING, is_glossary_page, parse_glossary
from ingest.models import GlossaryEntry, RunContext

JP_URL = "https://courts.delaware.gov/help/jpglossary.aspx"
CCP_URL = "https://courts.delaware.gov/help/ccpglossary.aspx"
FC_URL = "https://courts.delaware.gov/help/fcglossary.aspx"


# --- Fixtures ----------------------------------------------------------------

@pytest.fixture
def dash_html():
    """Dash form. The first entry's definition contains two further ` - `.

    Also carries the letter-jump nav, an intro paragraph before the first letter
    heading, a line with no separator, and a term with an empty definition —
    none of which may become entries.
    """
    return """
    <html><body>
      <nav><p>A | B | C | D</p></nav>
      <h1>Justice of the Peace Court Glossary</h1>
      <p>Use this glossary to look up common terms - and their meanings.</p>
      <h2 id="A">A</h2>
      <p><strong>Alias Request for Service</strong> - a second request for
         service - filed after the first attempt fails - and requiring a new
         fee</p>
      <p><strong>Arraignment</strong> - the first court appearance where the
         charges are read</p>
      <p>This line has no separator at all</p>
      <p><strong>Continuance</strong> - </p>
      <h2 id="P">P</h2>
      <p><strong>Prothonotary</strong> - the civil clerk of the Superior Court</p>
    </body></html>
    """


@pytest.fixture
def colon_html():
    """Colon form used by the live ccp/fc pages, definitions containing ` - `."""
    return """
    <html><body>
      <h2>A</h2>
      <p><strong>ACQUITTAL:</strong> A finding of not guilty - a verdict - by a
         judge or jury</p>
      <h2>P</h2>
      <p><strong>PFA:</strong> Protection From Abuse - a civil court order that
         limits contact</p>
    </body></html>
    """


@pytest.fixture
def zero_pair_html():
    """A glossary URL whose page carries no term/definition pairs at all."""
    return """
    <html><body>
      <h1>Family Court Glossary</h1>
      <p>This page is under construction.</p>
    </body></html>
    """


def _by_term(entries):
    return {entry.term: entry.definition for entry in entries}


# --- Req 11.1: page detection ------------------------------------------------

@pytest.mark.parametrize(
    "url",
    [
        CCP_URL,
        FC_URL,
        JP_URL,
        "https://courts.delaware.gov/HELP/FCGLOSSARY.ASPX",  # case-insensitive
        "https://courts.delaware.gov/help/jpglossary.aspx?lang=en",
    ],
)
def test_is_glossary_page_matches_the_three_identifiers(url):
    """Any GLOSSARY_IDENTIFIERS value in the path tags the page. Req 11.1."""
    assert is_glossary_page(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "https://courts.delaware.gov/help/fees.aspx",
        "https://courts.delaware.gov/help/",
        "https://courts.delaware.gov/help/index.aspx#jpglossary",  # fragment, not path
    ],
)
def test_is_glossary_page_rejects_non_glossary_urls(url):
    assert is_glossary_page(url) is False


# --- Req 11.2: split on the first separator only ------------------------------

def test_dash_form_splits_only_at_the_first_separator(dash_html):
    """A definition containing ` - ` keeps its inner dashes. Req 11.2."""
    definitions = _by_term(parse_glossary(dash_html, "jp", JP_URL))

    assert definitions["Alias Request for Service"] == (
        "a second request for service - filed after the first attempt fails - "
        "and requiring a new fee"
    )
    assert definitions["Arraignment"] == (
        "the first court appearance where the charges are read"
    )
    assert definitions["Prothonotary"] == "the civil clerk of the Superior Court"


def test_colon_form_splits_only_at_the_first_separator(colon_html):
    """The live colon markup splits at the colon, not at a dash inside the
    definition. Req 11.2."""
    definitions = _by_term(parse_glossary(colon_html, "ccp", CCP_URL))

    assert definitions["ACQUITTAL"] == "A finding of not guilty - a verdict - by a judge or jury"
    assert definitions["PFA"] == (
        "Protection From Abuse - a civil court order that limits contact"
    )


def test_skips_nav_intro_and_unseparated_or_empty_lines(dash_html):
    """Only real entries survive: no nav, no intro prose, no empty definition."""
    entries = parse_glossary(dash_html, "jp", JP_URL)

    assert [entry.term for entry in entries] == [
        "Alias Request for Service",
        "Arraignment",
        "Prothonotary",
    ]
    assert all(entry.definition.strip() == entry.definition for entry in entries)
    assert all(entry.term.strip() == entry.term for entry in entries)


def test_collapses_html_whitespace_and_nbsp():
    """Indentation, newlines, and &nbsp; normalise to single spaces. Req 11.2."""
    html = (
        "<html><body><h2>A</h2>"
        "<p><strong>&nbsp;Answer&nbsp;</strong> -\n"
        "   the\u00a0defendant's   written    response\n</p>"
        "</body></html>"
    )

    entries = parse_glossary(html, "ccp", CCP_URL)

    assert len(entries) == 1
    assert entries[0].term == "Answer"
    assert entries[0].definition == "the defendant's written response"


# --- Req 11.2: zero-pair page is loud but non-fatal ---------------------------

def test_zero_pair_page_warns_and_returns_empty_list(zero_pair_html):
    """Empty glossary appends the named warning and returns []. Req 11.2."""
    ctx = RunContext()

    entries = parse_glossary(zero_pair_html, "family", FC_URL, ctx)

    assert entries == []
    assert len(ctx.warnings) == 1
    warning = ctx.warnings[0]
    assert warning.startswith(ZERO_PAIRS_WARNING)
    assert FC_URL in warning


def test_zero_pair_page_without_context_does_not_raise(zero_pair_html):
    """`ctx` is optional; a broken glossary must not take the run down."""
    assert parse_glossary(zero_pair_html, "family", FC_URL) == []


def test_page_with_entries_adds_no_warning(dash_html):
    ctx = RunContext()

    parse_glossary(dash_html, "jp", JP_URL, ctx)

    assert ctx.warnings == []


# --- Req 11.3: every entry carries court and source_url ----------------------

@pytest.mark.parametrize(
    "fixture_name, court, source_url",
    [
        ("dash_html", "jp", JP_URL),
        ("colon_html", "ccp", CCP_URL),
    ],
)
def test_every_entry_is_populated_with_court_and_source_url(
    request, fixture_name, court, source_url
):
    """All four JSONL fields are present on every entry. Req 11.3."""
    html = request.getfixturevalue(fixture_name)

    entries = parse_glossary(html, court, source_url)

    assert entries, "fixture should yield at least one entry"
    for entry in entries:
        assert isinstance(entry, GlossaryEntry)
        assert entry.court == court
        assert entry.source_url == source_url
        assert entry.term
        assert entry.definition
