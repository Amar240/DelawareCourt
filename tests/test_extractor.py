"""Unit tests for `ingest.extractor` title/heading cleaning and metadata
derivation (Req 8.3, 9.2, 9.3, 9.4, 9.6, 9.7).

The metadata tests run against the real `data/assigned_urls.txt`, not invented
URLs. Derivation here is prefix- and segment-matching tuned to this site's
naming (`jpfees.aspx`, `fc_criminal-spanish.aspx`, `/help/fees/`), so a
hand-written URL would test the rule while missing the corpus it exists to
classify. The coverage tests assert the whole 308-URL court and section
distribution, which is what catches a prefix-ordering regression that only
misclassifies a handful of pages.

`section` and the section-aware `topic` rule get a case per section: the list
spans sixteen of them, and the old `/help/`-only topic rule collapsed the 207
non-`/help/` URLs into `general`, so a regression there is invisible in any test
that only looks at `/help/` pages.

No network access: every fixture is inline HTML.
"""

from collections import Counter
from pathlib import Path

import pytest

from ingest.config import GENERAL_TOPIC, ROOT_SECTION, SECTIONS
from ingest.extractor import (
    clean_headings,
    clean_title,
    derive_court,
    derive_language,
    derive_page_type,
    derive_section,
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
    """The 308 assigned URLs, exactly as the pipeline reads them."""
    urls = [line.strip() for line in URL_LIST_PATH.read_text().splitlines() if line.strip()]
    assert len(urls) == 308, f"expected 308 assigned URLs, found {len(urls)}"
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


# --- Req 9.2: `section` and the section-aware `topic` rule -------------------

_SECTION_CASES = [
        # One real URL per section in the assigned list, so a section that stops
        # deriving is a named failure rather than a shifted count.
        ("https://courts.delaware.gov/help/fees/jpfees.aspx", "help", "fees"),
        ("https://courts.delaware.gov/aoc/ada.aspx", "aoc", "ada"),
        ("https://courts.delaware.gov/locations/ccp_kt.aspx", "locations", "ccp_kt"),
        (
            "https://courts.delaware.gov/childadvocate/about-us/legislation.aspx",
            "childadvocate",
            "about-us",
        ),
        ("https://courts.delaware.gov/lawlibraries/catalog.aspx", "lawlibraries", "catalog"),
        ("https://courts.delaware.gov/childdeath/drowning.aspx", "childdeath", "drowning"),
        ("https://courts.delaware.gov/publicguardian/caselaw.aspx", "publicguardian", "caselaw"),
        ("https://courts.delaware.gov/declt/members.aspx", "declt", "members"),
        ("https://courts.delaware.gov/efiling/eflexhelp.aspx", "efiling", "eflexhelp"),
        ("https://courts.delaware.gov/drpc/minutes.aspx", "drpc", "minutes"),
        ("https://courts.delaware.gov/supreme/oralarguments.aspx", "supreme", "oralarguments"),
        # Single-segment sections: nothing after the section, so topic is the
        # documented fallback rather than a missing value.
        ("https://courts.delaware.gov/rules/", "rules", GENERAL_TOPIC),
        ("https://courts.delaware.gov/opinions/", "opinions", GENERAL_TOPIC),
        ("https://courts.delaware.gov/feedback/", "feedback", GENERAL_TOPIC),
        ("https://courts.delaware.gov/cascade/", "cascade", GENERAL_TOPIC),
        ("https://courts.delaware.gov/career/", "career", GENERAL_TOPIC),
        ("https://courts.delaware.gov/help/", "help", GENERAL_TOPIC),
]


@pytest.mark.parametrize("url, section, topic", _SECTION_CASES)
def test_derive_section_and_topic_per_section(url, section, topic):
    """Every section derives, and topic is the segment after it (Req 9.2)."""
    assert derive_section(url) == section
    assert derive_topic(url) == topic


def test_every_section_in_the_enum_has_a_case():
    """The parametrised cases above cover every value in `config.SECTIONS`.

    Guards the enum against growing without a test: a section added to config
    with no case here would otherwise be enforced by the validator and exercised
    by nothing.
    """
    covered = {section for _, section, _ in _SECTION_CASES} | {ROOT_SECTION}
    assert covered == set(SECTIONS), (
        f"sections with no test case: {sorted(set(SECTIONS) - covered)}"
    )


def test_site_root_is_the_root_section():
    """No path segments at all — the one case with no section segment to read."""
    assert derive_section("https://courts.delaware.gov/") == ROOT_SECTION
    assert derive_section("https://courts.delaware.gov") == ROOT_SECTION
    assert derive_topic("https://courts.delaware.gov/") == GENERAL_TOPIC


def test_root_level_file_is_the_root_section():
    """A single segment carrying an extension is a page at the root, not a section."""
    assert derive_section("https://courts.delaware.gov/index.aspx") == ROOT_SECTION


def test_unknown_section_is_returned_verbatim_and_warned(ctx):
    """An unrecognised section is reported, not bucketed as `other`.

    The enum is what the validator enforces, so a new section has to surface with
    its real name attached — masking it would let the assigned list grow a
    section the pipeline silently mishandles.
    """
    assert derive_section("https://courts.delaware.gov/probation/x.aspx", ctx) == "probation"
    assert any("probation" in warning for warning in ctx.warnings)


def test_section_and_topic_are_case_folded():
    """The list spells the same directory both ways (`/help/Appeals/`, `/help/appeals/`)."""
    assert derive_topic("https://courts.delaware.gov/help/Appeals/ccpadmappeals.aspx") == "appeals"
    assert derive_topic("https://courts.delaware.gov/help/appeals/") == "appeals"
    assert derive_section("https://courts.delaware.gov/AOC/ada.aspx") == "aoc"


def test_topic_strips_the_file_extension():
    """`/aoc/ada.aspx` is topic `ada`, not `ada.aspx` (the old rule's rough edge).

    Matters most on the many two-segment `/help/` pages (`/help/ccp_civil.aspx`),
    which the `/help/`-only rule used to report with the extension attached.
    """
    assert derive_topic("https://courts.delaware.gov/help/ccp_civil.aspx") == "ccp_civil"
    assert derive_topic("https://courts.delaware.gov/aoc/annualreports.aspx") == "annualreports"


def test_topic_falls_back_to_general_only_without_a_second_segment():
    """`general` now means "nothing after the section", not "not under /help/".

    The old rule returned `general` for every non-`/help/` URL, which put 207 of
    the 308 assigned pages in one bucket.
    """
    assert derive_topic("https://courts.delaware.gov/opinions/") == GENERAL_TOPIC
    # Same URL with a filename now derives a real topic instead of `general`.
    assert derive_topic("https://courts.delaware.gov/opinions/supreme.aspx") == "supreme"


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
    assert len(directories) == 32
    for url in directories:
        assert derive_page_type(url) == "index", url
        assert derive_court(url) == "general", url


# --- Corpus-wide coverage ----------------------------------------------------

def test_court_distribution_over_assigned_urls(assigned_urls):
    """The recorded court distribution across all 308 URLs (Req 9.3, 9.4).

    A prefix-ordering or fallback regression shifts a couple of counts without
    breaking any single-URL case, which is what this catches.

    `general` dominates because court is a *filename* prefix match and most pages
    outside `/help/` are not court-specific — `/aoc/annualreports.aspx` belongs to
    the administrative office, not to a court. That is the correct answer for
    them, and it is why `section` exists: court cannot carry the filter load for
    two-thirds of this corpus.
    """
    assert Counter(derive_court(url) for url in assigned_urls) == {
        "general": 208,
        "jp": 43,
        "ccp": 23,
        "family": 18,
        "superior": 7,
        "chancery": 5,
        "supreme": 4,
    }


def test_section_distribution_over_assigned_urls(assigned_urls):
    """The recorded section distribution across all 308 URLs (Req 9.2).

    `help` is 102 rather than 101 because the one `dev.courts.state.de.us` entry
    is a `/help/proceedings/` page: its host is non-production but its path is
    not, and section reads the path.
    """
    assert Counter(derive_section(url) for url in assigned_urls) == {
        "help": 102,
        "aoc": 77,
        "locations": 40,
        "childadvocate": 35,
        "lawlibraries": 13,
        "childdeath": 11,
        "publicguardian": 10,
        "declt": 5,
        "efiling": 5,
        "drpc": 4,
        "career": 1,
        "cascade": 1,
        "feedback": 1,
        "opinions": 1,
        "rules": 1,
        "supreme": 1,
    }


def test_every_assigned_section_is_in_the_enum(assigned_urls):
    """No assigned URL derives a section outside `config.SECTIONS` (Req 9.2).

    The validator enforces the same enum on the corpus; this catches the mismatch
    at the derivation end, where the fix is a one-line config change rather than a
    failed run.
    """
    unknown = sorted({derive_section(url) for url in assigned_urls} - set(SECTIONS))
    assert not unknown, f"sections missing from config.SECTIONS: {unknown}"


def test_section_aware_topic_empties_the_general_bucket(assigned_urls):
    """Topic is a usable facet across the whole corpus now, not just `/help/`.

    This is the regression the `section` work exists to prevent. Under the old
    `/help/`-only rule 207 of these 308 URLs derived `general`; only the 14 URLs
    with no second path segment should now.
    """
    general = [url for url in assigned_urls if derive_topic(url) == GENERAL_TOPIC]
    assert len(general) == 14
    for url in general:
        assert derive_topic(url) == GENERAL_TOPIC, url
        # `general` must mean "nothing after the section", nothing else.
        assert is_directory_url(url), url


def test_every_assigned_url_has_a_non_empty_topic_and_valid_enums(assigned_urls):
    """Topic is always populated; page_type and language stay in their enums.

    Topic is no longer checked against a fixed vocabulary: it is now scoped within
    a section and the 308 URLs produce 137 distinct values, so an allow-list would
    be a copy of the URL list. What matters is that it is always present, lower
    case, and carries no file extension.
    """
    page_types = {"fee_schedule", "glossary", "procedure", "faq", "index", "links", "other"}

    for url in assigned_urls:
        topic = derive_topic(url)
        assert topic, url
        assert topic == topic.casefold(), url
        assert not topic.endswith(".aspx"), url
        assert derive_page_type(url) in page_types, url
        assert derive_language(url) in {"en", "es"}, url


def test_two_assigned_urls_are_spanish(assigned_urls):
    """Req 9.7: only the two `-spanish` filenames carry the marker.

    `civilvideos_spanish.aspx` is deliberately *not* one of them — it spells the
    marker with an underscore, and Req 9.7 pins the rule to `-spanish`. Worth
    reporting to the Courts as an inconsistency in their own naming rather than
    quietly widening the rule here.
    """
    spanish = [url for url in assigned_urls if derive_language(url) == "es"]
    assert spanish == [
        "https://courts.delaware.gov/help/legalassistance-spanish.aspx",
        SPANISH_URL,
    ]


def test_section_root_topic_fallback_is_not_warned(ctx):
    """A section root has no second segment by design — that is not a warning.

    14 of the 308 assigned URLs are section roots. Warning on each would put 14
    lines of noise in the Run_Report for the documented normal case and teach an
    operator to skip the warnings section, which is where the real findings are.
    """
    for url in (
        "https://courts.delaware.gov/aoc/",
        "https://courts.delaware.gov/rules/",
        "https://courts.delaware.gov/",
    ):
        assert derive_topic(url, ctx) == GENERAL_TOPIC

    assert ctx.warnings == []


def test_topic_is_never_empty_for_a_degenerate_segment(ctx):
    """A dot-leading segment still yields a usable topic rather than `""`.

    `topic` being non-empty is an invariant the validator's enum check leans on,
    so the degenerate shapes are pinned here rather than left to chance.
    """
    assert derive_topic("https://courts.delaware.gov/help/.aspx", ctx)
    assert derive_topic("https://courts.delaware.gov/help//", ctx) == GENERAL_TOPIC
