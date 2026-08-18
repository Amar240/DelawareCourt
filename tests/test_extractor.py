"""Unit tests for `ingest.extractor` title/heading cleaning and metadata
derivation (Req 8.3, 9.2, 9.3, 9.4, 9.6, 9.7).

The metadata tests run against the real `data/assigned_urls.txt`, not invented
URLs. Derivation here is prefix- and segment-matching tuned to this site's
naming (`jpfees.aspx`, `fc_criminal-spanish.aspx`, `/help/fees/`), so a
hand-written URL would test the rule while missing the corpus it exists to
classify. The coverage test asserts the whole 60-URL court distribution the
design records, which is what catches a prefix-ordering regression that only
misclassifies a handful of pages.

No network access: every fixture is inline HTML.
"""

from collections import Counter
from pathlib import Path

import pytest

from ingest.extractor import (
    clean_headings,
    clean_title,
    derive_court,
    derive_language,
    derive_page_type,
    derive_topic,
    is_directory_url,
)
from ingest.models import RunContext

URL_LIST_PATH = Path(__file__).resolve().parents[1] / "data" / "assigned_urls.txt"

# Contract §4's title example, verbatim — the wrapped form the site actually
# serves, with the suffix chained across two CRLF-broken lines.
CONTRACT_TITLE_RAW = (
    "Fees and Filings for the Delaware Justice of the Peace Court - \r\n"
    "    Help & Support\r\n        - Delaware Courts - State of Delaware"
)
CONTRACT_TITLE_CLEAN = "Fees and Filings for the Delaware Justice of the Peace Court"

# Real URLs from the assigned list, named for what each one pins down.
JP_FEES_URL = "https://courts.delaware.gov/help/fees/jpfees.aspx"
FEES_INDEX_URL = "https://courts.delaware.gov/help/fees/"
SPANISH_URL = "https://courts.delaware.gov/help/proceedings/fc_criminal-spanish.aspx"


@pytest.fixture
def ctx():
    return RunContext()


@pytest.fixture(scope="module")
def assigned_urls():
    """The 60 assigned URLs, exactly as the pipeline reads them."""
    urls = [line.strip() for line in URL_LIST_PATH.read_text().splitlines() if line.strip()]
    assert len(urls) == 60, f"expected 60 assigned URLs, found {len(urls)}"
    return urls


def _title_html(title: str) -> str:
    return f"<html><head><title>{title}</title></head><body><p>body</p></body></html>"


# --- Req 8.3: title cleaning -------------------------------------------------

def test_clean_title_strips_contract_multiline_suffix(ctx):
    """The contract §4 example collapses and loses its whole chained suffix."""
    assert clean_title(_title_html(CONTRACT_TITLE_RAW), url=JP_FEES_URL, context=ctx) == (
        CONTRACT_TITLE_CLEAN
    )


def test_clean_title_collapses_internal_whitespace(ctx):
    """Newlines and runs of spaces inside the kept part become single spaces."""
    raw = "Judgments in the\r\n   Court of Common\tPleas - Delaware Courts"
    assert clean_title(_title_html(raw), context=ctx) == "Judgments in the Court of Common Pleas"


def test_clean_title_falls_back_to_h1_when_title_is_only_suffix(ctx):
    """A title that reduces to nothing must not produce an empty title."""
    html = (
        "<html><head><title> - Delaware Courts - State of Delaware</title></head>"
        "<body><h1>Fees and Filings for the Delaware Justice of the Peace Court</h1></body></html>"
    )
    assert clean_title(html, url=JP_FEES_URL, context=ctx) == CONTRACT_TITLE_CLEAN
    assert any("used first <h1>" in warning for warning in ctx.warnings)


def test_clean_title_h1_fallback_skips_junk_headings(ctx):
    """The chrome `MENU` h1 is not a title."""
    html = "<html><body><h1>MENU</h1><h1>Garage Keeper Rules</h1></body></html>"
    assert clean_title(html, context=ctx) == "Garage Keeper Rules"


def test_clean_title_returns_empty_and_warns_when_nothing_available(ctx):
    """Missing title is the chunker's problem to reject (Req 13.2), not ours to invent."""
    assert clean_title("<html><body><p>text only</p></body></html>", context=ctx) == ""
    assert any("no <title> or <h1>" in warning for warning in ctx.warnings)


def test_clean_title_keeps_court_name_inside_a_real_title(ctx):
    """`Delaware Courts` without the leading separator is content, not suffix."""
    raw = "Delaware Courts Filing Information - Help & Support"
    assert clean_title(_title_html(raw), context=ctx) == "Delaware Courts Filing Information"


# --- Req 8.3: heading cleaning -----------------------------------------------

def test_clean_headings_drops_junk_and_keeps_h1_h2_in_order(ctx):
    """MENU/Navigation/empty go; h3 is section-internal; document order holds."""
    html = """
    <html><body>
      <h1>MENU</h1>
      <h2>Navigation</h2>
      <h2>   </h2>
      <h1>Fees and Filings</h1>
      <h3>Not a kept level</h3>
      <h2>Civil\r\n   Filing Fees</h2>
      <h2>Criminal Filing Fees</h2>
    </body></html>
    """
    assert clean_headings(html, url=JP_FEES_URL, context=ctx) == [
        "Fees and Filings",
        "Civil Filing Fees",
        "Criminal Filing Fees",
    ]


def test_clean_headings_drops_junk_case_insensitively_and_deduplicates(ctx):
    """`Menu` is the same chrome as `MENU`; a repeated heading adds nothing."""
    html = """
    <html><body>
      <h2>Menu</h2>
      <h1>Small Claims</h1>
      <h2>Small Claims</h2>
    </body></html>
    """
    assert clean_headings(html, context=ctx) == ["Small Claims"]


def test_clean_headings_reports_missing_space_defect_without_repairing_it(ctx):
    """Contract §4: log the site's missing-space bug, leave the text alone."""
    html = "<html><body><h1>Justiceof the Peace Court</h1></body></html>"
    assert clean_headings(html, url=JP_FEES_URL, context=ctx) == ["Justiceof the Peace Court"]
    assert any("missing-space defect" in warning for warning in ctx.warnings)


def test_clean_headings_on_page_without_headings(ctx):
    assert clean_headings("<html><body><p>text</p></body></html>", context=ctx) == []


# --- Req 9.2, 9.3, 9.4, 9.7: derivation on real assigned URLs ----------------

def test_jpfees_url_derives_fees_topic_and_jp_court():
    """Contract §4's own example page: topic from the segment, court from the filename."""
    assert derive_topic(JP_FEES_URL) == "fees"
    assert derive_court(JP_FEES_URL) == "jp"
    assert derive_page_type(JP_FEES_URL) == "fee_schedule"
    assert derive_language(JP_FEES_URL) == "en"


def test_directory_url_is_general_and_index():
    """A path ending in `/` carries no filename, so court falls back (Req 9.4, 9.6)."""
    assert is_directory_url(FEES_INDEX_URL) is True
    assert derive_topic(FEES_INDEX_URL) == "fees"
    assert derive_court(FEES_INDEX_URL) == "general"
    assert derive_page_type(FEES_INDEX_URL) == "index"


def test_spanish_filename_derives_es_language():
    """The one `-spanish` page in the corpus (Req 9.7)."""
    assert derive_language(SPANISH_URL) == "es"
    assert derive_court(SPANISH_URL) == "family"
    assert derive_topic(SPANISH_URL) == "proceedings"


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://courts.delaware.gov/help/judgments/ccp.aspx", "ccp"),
        ("https://courts.delaware.gov/help/judgments/family.aspx", "family"),
        ("https://courts.delaware.gov/help/proceedings/fc_truancy.aspx", "family"),
        ("https://courts.delaware.gov/help/judgments/jp-revive.aspx", "jp"),
        ("https://courts.delaware.gov/help/proceedings/superior.aspx", "superior"),
        ("https://courts.delaware.gov/help/proceedings/supreme.aspx", "supreme"),
        ("https://courts.delaware.gov/help/fees/supremefees.aspx", "supreme"),
        ("https://courts.delaware.gov/help/proceedings/chancery.aspx", "chancery"),
        # No recognised prefix anywhere in the filename → general (Req 9.4).
        ("https://courts.delaware.gov/help/garagekeeper/garagerule.aspx", "general"),
        ("https://courts.delaware.gov/help/links/gov.aspx", "general"),
        ("https://courts.delaware.gov/help/links/natlinks.aspx", "general"),
    ],
)
def test_derive_court_from_real_filenames(url, expected):
    assert derive_court(url) == expected


def test_derive_court_prefix_match_is_case_insensitive():
    """Req 9.3 requires case-insensitive matching; the live list is lowercase."""
    assert derive_court("https://courts.delaware.gov/help/fees/JPFees.aspx") == "jp"
    assert derive_court("https://courts.delaware.gov/help/proceedings/CHANCERY.ASPX") == "chancery"


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://courts.delaware.gov/help/changename/", "changename"),
        ("https://courts.delaware.gov/help/garagekeeper/garagerule.aspx", "garagekeeper"),
        ("https://courts.delaware.gov/help/judgments/jp.aspx", "judgments"),
        ("https://courts.delaware.gov/help/landlordtenant/", "landlordtenant"),
        ("https://courts.delaware.gov/help/licensesregistrations/", "licensesregistrations"),
        ("https://courts.delaware.gov/help/links/natlinks.aspx", "links"),
        ("https://courts.delaware.gov/help/proceedings/jp_faqs.aspx", "proceedings"),
        # The one non-production host: the path, and so the topic, is unchanged.
        ("https://dev.courts.state.de.us/help/proceedings/ccp_nonjurytrial.aspx", "proceedings"),
    ],
)
def test_derive_topic_from_real_urls(url, expected):
    assert derive_topic(url) == expected


def test_derive_topic_falls_back_to_general_without_help_segment():
    assert derive_topic("https://courts.delaware.gov/opinions/supreme.aspx") == "general"


# --- Req 9.6 and page_type on real URLs --------------------------------------

@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://courts.delaware.gov/help/proceedings/", "index"),
        ("https://courts.delaware.gov/help/fees/ccpfees.aspx", "fee_schedule"),
        ("https://courts.delaware.gov/help/fees/familyfiling.aspx", "fee_schedule"),
        ("https://courts.delaware.gov/help/proceedings/jpglossary.aspx", "glossary"),
        ("https://courts.delaware.gov/help/proceedings/jp_faqs.aspx", "faq"),
        ("https://courts.delaware.gov/help/links/gov.aspx", "links"),
        ("https://courts.delaware.gov/help/judgments/jp-nonsuit.aspx", "procedure"),
    ],
)
def test_derive_page_type_from_real_urls(url, expected):
    assert derive_page_type(url) == expected


def test_directory_rule_wins_over_filename_heuristics(assigned_urls):
    """Every directory-style assigned URL is `index`, whatever its topic (Req 9.6)."""
    directories = [url for url in assigned_urls if is_directory_url(url)]
    assert len(directories) == 8
    for url in directories:
        assert derive_page_type(url) == "index", url
        assert derive_court(url) == "general", url


# --- Corpus-wide coverage ----------------------------------------------------

def test_court_distribution_over_assigned_urls(assigned_urls):
    """The design's recorded distribution across all 60 URLs (Req 9.3, 9.4).

    A prefix-ordering or fallback regression shifts a couple of counts without
    breaking any single-URL case, which is what this catches.
    """
    assert Counter(derive_court(url) for url in assigned_urls) == {
        "jp": 22,
        "ccp": 13,
        "general": 11,
        "family": 10,
        "supreme": 2,
        "superior": 1,
        "chancery": 1,
    }


def test_every_assigned_url_has_a_known_topic_and_valid_enums(assigned_urls):
    """Topic, page_type, and language stay inside their documented value sets."""
    known_topics = {
        "changename",
        "fees",
        "garagekeeper",
        "judgments",
        "landlordtenant",
        "licensesregistrations",
        "links",
        "proceedings",
    }
    page_types = {"fee_schedule", "glossary", "procedure", "faq", "index", "links", "other"}

    for url in assigned_urls:
        assert derive_topic(url) in known_topics, url
        assert derive_page_type(url) in page_types, url
        assert derive_language(url) in {"en", "es"}, url


def test_exactly_one_assigned_url_is_spanish(assigned_urls):
    """Req 9.7: only `fc_criminal-spanish.aspx` carries the marker."""
    spanish = [url for url in assigned_urls if derive_language(url) == "es"]
    assert spanish == [SPANISH_URL]
