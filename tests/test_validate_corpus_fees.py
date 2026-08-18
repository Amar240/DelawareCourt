"""Tests for the validator's fee-page dollar-amount check.

`scripts/validate_corpus.py` is a script, not a package module, so it is loaded
here by path. That is deliberate: the check under test is the one that decides
whether a corpus is publishable, and it should not have to move into `ingest/`
just to be testable.

The check consults the *source HTML* for any fee page whose chunks carry no
dollar amount, because "no amount in the chunks" has two causes and only one is a
pipeline defect:

- the source has an amount   -> extraction dropped the fee table   -> FAIL
- the source has none either -> the page genuinely lists no fees   -> NOTE
- no readable cache entry    -> the two are indistinguishable      -> FAIL

`data/cache/` is redirected into `tmp_path` by rebinding `fetcher.CACHE_DIR`,
which `cache_path()` reads at call time, so nothing here touches the real cache
or the network.
"""

from __future__ import annotations

import importlib.util
import os
import pathlib
import sys

import pytest

from ingest import fetcher

_SCRIPT = (
    pathlib.Path(__file__).resolve().parent.parent / "scripts" / "validate_corpus.py"
)


def _load_validator():
    """Import `scripts/validate_corpus.py` as a module object.

    Registered in `sys.modules` *before* execution: the script defines dataclasses,
    and on Python 3.9 `@dataclass` resolves annotations through
    `sys.modules[cls.__module__]`, which does not exist yet during `exec_module`.
    """
    spec = importlib.util.spec_from_file_location("validate_corpus", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


validator = _load_validator()

FEE_URL = "https://courts.delaware.gov/help/fees/familyfiling.aspx"
OTHER_FEE_URL = "https://courts.delaware.gov/help/fees/jpfees.aspx"

# The real shape of the page that motivated this: one table with no money in it,
# and the only `$` characters on the page are jQuery calls inside a script.
FEE_LESS_HTML = """<html><head>
<script type="text/javascript">
  $(document).ready(function () { $('#nav').addClass('open'); $.ajax({url: '/x'}); });
</script>
<style>.fee { content: "$1"; }</style>
</head><body>
<h1>Family Court Filing Requirements</h1>
<table><tr><th>Matter</th><th>Number of Copies for Filing</th></tr>
<tr><td>Petition for Custody</td><td>3</td></tr></table>
</body></html>"""

# A page whose fee table is real, so losing it in extraction is a defect.
PRICED_HTML = """<html><head>
<script>$(document).ready(function () { $('#nav').show(); });</script>
</head><body>
<h1>Justice of the Peace Court Fees</h1>
<table><tr><td>Civil filing fee</td><td>$45.00</td></tr></table>
</body></html>"""


@pytest.fixture(autouse=True)
def cache_in_tmp(tmp_path, monkeypatch):
    """Redirect the HTML cache into `tmp_path` for every test in this module."""
    monkeypatch.setattr(fetcher, "CACHE_DIR", str(tmp_path / "cache"))


def record(url, text, page_type="fee_schedule", page_id="abc123abc123"):
    """One corpus line, carrying only the fields this check reads."""
    return {
        "page_id": page_id,
        "url": url,
        "page_type": page_type,
        "text": text,
    }


def records(*entries):
    """`[(line_number, record), ...]`, as `_load_corpus()` returns."""
    return list(enumerate(entries, start=1))


# --- The source-HTML strip ---------------------------------------------------

def test_script_and_style_contents_are_stripped_before_the_dollar_test():
    """jQuery must not count as a dollar amount.

    Every page on this site loads jQuery, so without stripping `<script>` bodies
    the source check would answer "has a dollar amount" for every page and the
    whole distinction would collapse.
    """
    stripped = validator._strip_scripts_and_styles(FEE_LESS_HTML)

    assert "$(document)" not in stripped
    assert '"$1"' not in stripped
    # The markup between and around the stripped elements survives.
    assert "Number of Copies for Filing" in stripped
    assert not validator.SOURCE_DOLLAR_AMOUNT.search(stripped)


def test_an_unclosed_script_is_stripped_to_the_end_of_the_document():
    """A truncated script tag drops the tail rather than leaking `$(` into the test."""
    stripped = validator._strip_scripts_and_styles(
        "<body><p>Fees</p><script>var f = $('#x');"
    )

    assert "$(" not in stripped
    assert "Fees" in stripped


def test_an_entity_encoded_dollar_amount_counts_as_an_amount():
    """`&#36;45` in the source is a fee. Reading it as "no fees" would downgrade
    a genuine extraction failure to a harmless note."""
    assert validator.SOURCE_DOLLAR_AMOUNT.search("<td>&#36;45.00</td>")
    assert validator.SOURCE_DOLLAR_AMOUNT.search("<td>&dollar;45</td>")
    # Still an amount, not a bare sign: a lone `$` does not qualify.
    assert not validator.SOURCE_DOLLAR_AMOUNT.search("<p>fees vary ($)</p>")


# --- The three verdicts ------------------------------------------------------

def test_fee_page_with_an_amount_in_its_chunks_passes_without_reading_the_cache():
    """The ordinary case: an amount in the corpus, so the source is irrelevant."""
    result = validator.check_fee_dollar_amounts(
        records(record(OTHER_FEE_URL, "Civil filing fee $45.00"))
    )

    assert result.status == validator.PASS
    assert not result.failed


def test_missing_amount_fails_when_the_source_html_has_one():
    """Chunks without an amount, source with one: extraction dropped the table."""
    fetcher.write_cache(OTHER_FEE_URL, PRICED_HTML)

    result = validator.check_fee_dollar_amounts(
        records(record(OTHER_FEE_URL, "Fees may be waived on application."))
    )

    assert result.status == validator.FAIL
    assert result.failed
    assert any("include_tables=True" in detail for detail in result.details)


def test_missing_amount_is_a_note_when_the_source_html_has_none_either():
    """The `familyfiling.aspx` case: nothing was lost, so this is not a defect.

    Reported as a distinct non-failing status rather than a silent PASS — a fee
    page with no fees on it is a content finding for the Courts.
    """
    fetcher.write_cache(FEE_URL, FEE_LESS_HTML)

    result = validator.check_fee_dollar_amounts(
        records(record(FEE_URL, "Matter Number of Copies for Filing Petition 3"))
    )

    assert result.status == validator.NOTE
    assert not result.failed
    assert result.clean
    assert any("genuinely lists no fees" in detail for detail in result.details)


def test_a_priced_page_and_a_fee_less_page_together_still_only_note():
    """One real fee page plus one fee-less page is a passing run with a note."""
    fetcher.write_cache(FEE_URL, FEE_LESS_HTML)

    result = validator.check_fee_dollar_amounts(
        records(
            record(OTHER_FEE_URL, "Civil filing fee $45.00", page_id="111111111111"),
            record(FEE_URL, "Number of Copies for Filing", page_id="222222222222"),
        )
    )

    assert result.status == validator.NOTE
    assert "1 of 2" in result.summary or "1 of 2 fee_schedule" in result.summary
    assert len(result.details) == 1


def test_missing_cache_entry_fails_because_the_two_cases_are_indistinguishable():
    """No source means no answer, and passing on "don't know" retires the check."""
    assert not os.path.exists(fetcher.cache_path(FEE_URL))

    result = validator.check_fee_dollar_amounts(
        records(record(FEE_URL, "Matter Number of Copies for Filing"))
    )

    assert result.status == validator.FAIL
    assert result.failed
    detail = result.details[0]
    assert "no cache entry" in detail
    assert "--use-cache" in detail


def test_corrupt_cache_entry_fails_rather_than_reading_as_fee_less():
    """An unreadable entry is the unknown case too, not an implicit "no fees"."""
    fetcher.write_cache(FEE_URL, FEE_LESS_HTML)
    with open(fetcher.cache_path(FEE_URL), "wb") as handle:
        handle.write(b"")

    result = validator.check_fee_dollar_amounts(
        records(record(FEE_URL, "Matter Number of Copies for Filing"))
    )

    assert result.status == validator.FAIL
    assert "could not be consulted" in result.details[0]


# --- The branch that must keep working ---------------------------------------

def test_fee_pages_typed_as_something_else_still_fail():
    """A corpus with `/help/fees/` pages but no `fee_schedule` type is a
    page_type derivation bug, and vacuously passing would hide this check
    permanently. Unchanged by the source-HTML narrowing."""
    result = validator.check_fee_dollar_amounts(
        records(record(OTHER_FEE_URL, "Civil filing fee $45.00", page_type="other"))
    )

    assert result.status == validator.FAIL
    assert OTHER_FEE_URL in result.details


def test_a_corpus_with_no_fee_pages_at_all_passes():
    """Nothing to check is a pass, as long as no `/help/fees/` page is misfiled."""
    result = validator.check_fee_dollar_amounts(
        records(
            record(
                "https://courts.delaware.gov/help/proceedings/jp_civil.aspx",
                "How to file a civil complaint",
                page_type="procedure",
            )
        )
    )

    assert result.status == validator.PASS
