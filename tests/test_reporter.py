"""Unit tests for `ingest.reporter` (Req 7.1, 19.4, 19.5).

Two guarantees carry the deliverables here, and both are easy to lose silently:
`broken_links.csv` must exist with its header even on a clean run, and the run
report must show all seven courts including the zeros — a court missing from the
table looks the same as a court nobody looked at.

Every test writes under pytest's `tmp_path`, never into `data/`, so running the
suite cannot clobber a real run's output.
"""

import csv

from ingest.models import FetchResult, RunStats
from ingest.reporter import (
    BROKEN_LINKS_HEADER,
    COURT_ORDER,
    render_report,
    write_broken_links,
    write_report,
)


# --- Builders ----------------------------------------------------------------

def make_fetch_result(url, status, failure_reason=None, fetched_at="2026-04-01T12:00:00+00:00"):
    """A FetchResult with only the fields the reporter reads varied."""
    return FetchResult(
        url=url,
        canonical_url=url,
        status=status,
        http_status=None,
        html=None,
        last_modified=None,
        fetched_at=fetched_at,
        host_rewritten=False,
        original_url=None,
        failure_reason=failure_reason,
    )


def make_run_stats(court_counts=None, topic_counts=None):
    """A fully populated RunStats; `court_counts` is what each test varies."""
    return RunStats(
        pages_attempted=60,
        pages_indexed=59,
        soft_404_count=1,
        hard_failure_count=0,
        robots_blocked_count=0,
        host_rewrites=[("https://cts.delaware.gov/help/fees.aspx",
                        "https://courts.delaware.gov/help/fees.aspx")],
        suspect_pages=[("https://courts.delaware.gov/help/short.aspx", 120)],
        chunk_count=412,
        total_tokens=180_000,
        embedding_model="amazon.titan-embed-text-v2:0",
        embedding_failures=0,
        court_counts=court_counts if court_counts is not None else {
            court: 3 for court in COURT_ORDER
        },
        topic_counts=topic_counts or {},
        discovered_links=[],
    )


def read_csv(path):
    with open(path, encoding="utf-8", newline="") as handle:
        return list(csv.reader(handle))


# --- Req 7.1: broken_links.csv --------------------------------------------------

def test_clean_run_still_writes_the_header_row(tmp_path):
    """Zero failures produces a file with the header and nothing else. Req 7.1."""
    path = tmp_path / "broken_links.csv"

    write_broken_links([], str(path))

    assert path.exists()
    rows = read_csv(str(path))
    assert rows == [list(BROKEN_LINKS_HEADER)]
    assert rows[0] == ["url", "reason", "timestamp"]


def test_creates_missing_parent_directory(tmp_path):
    """The reporter owns creating its output directory, not the caller."""
    path = tmp_path / "nested" / "out" / "broken_links.csv"

    write_broken_links([], str(path))

    assert read_csv(str(path)) == [list(BROKEN_LINKS_HEADER)]


def test_failure_rows_carry_url_reason_and_timestamp(tmp_path):
    """One row per failed fetch, in the three pinned columns. Req 7.1, 7.2, 7.3."""
    path = tmp_path / "broken_links.csv"
    broken = [
        make_fetch_result(
            "https://courts.delaware.gov/help/gone.aspx",
            "soft_404",
            failure_reason="page not found",
            fetched_at="2026-04-01T12:00:00+00:00",
        ),
        make_fetch_result(
            "https://courts.delaware.gov/help/timeout.aspx",
            "hard_failure",
            fetched_at="2026-04-01T12:05:00+00:00",
        ),
    ]

    write_broken_links(broken, str(path))

    header, *rows = read_csv(str(path))
    assert header == list(BROKEN_LINKS_HEADER)
    assert rows == [
        [
            "https://courts.delaware.gov/help/gone.aspx",
            "soft-404: page not found",
            "2026-04-01T12:00:00+00:00",
        ],
        [
            "https://courts.delaware.gov/help/timeout.aspx",
            "hard failure",
            "2026-04-01T12:05:00+00:00",
        ],
    ]


def test_successful_fetches_never_reach_the_broken_links_file(tmp_path):
    """A caller passing the full result list cannot leak working pages."""
    path = tmp_path / "broken_links.csv"
    results = [
        make_fetch_result("https://courts.delaware.gov/help/fees.aspx", "ok"),
        make_fetch_result("https://courts.delaware.gov/help/gone.aspx", "hard_failure"),
    ]

    write_broken_links(results, str(path))

    rows = read_csv(str(path))
    assert len(rows) == 2
    assert rows[1][0] == "https://courts.delaware.gov/help/gone.aspx"


def test_rerun_rewrites_rather_than_appends(tmp_path):
    """Re-running the same input yields the same file, not doubled rows."""
    path = tmp_path / "broken_links.csv"
    broken = [make_fetch_result("https://courts.delaware.gov/help/gone.aspx", "soft_404")]

    write_broken_links(broken, str(path))
    write_broken_links(broken, str(path))

    assert len(read_csv(str(path))) == 2


# --- Req 19.4: every court appears, zeros included ---------------------------

def test_report_lists_all_seven_courts_including_zeros():
    """A court at zero gets a row rather than vanishing from the table. Req 19.4."""
    stats = make_run_stats(court_counts={"jp": 22, "ccp": 9, "family": 8})

    report = render_report(stats)

    court_table = report.split("## Coverage by Court", 1)[1].split("##", 1)[0]
    data_rows = [
        line for line in court_table.splitlines()
        if line.startswith("| ") and not line.startswith("| Court ")
    ]
    reported = [
        (cells[1].strip(), cells[2].strip())
        for cells in (row.split("|") for row in data_rows)
    ]

    assert [court for court, _ in reported] == list(COURT_ORDER)
    assert dict(reported)["jp"] == "22"
    for court in ("superior", "supreme", "chancery", "general"):
        assert dict(reported)[court] == "0"


def test_unexpected_court_key_is_reported_not_dropped():
    """An unrecognised court means the extractor changed; show it."""
    counts = {court: 1 for court in COURT_ORDER}
    counts["mystery"] = 4

    report = render_report(make_run_stats(court_counts=counts))

    assert "| mystery | 4 |" in report


# --- Req 19.5: zero-page court warns, run still succeeds ---------------------

def test_zero_page_court_produces_a_warning_naming_it():
    """`chancery: 0` warns and names chancery. Req 19.5."""
    counts = {court: 5 for court in COURT_ORDER}
    counts["chancery"] = 0

    report = render_report(make_run_stats(court_counts=counts))

    warnings_section = report.split("## Warnings", 1)[1].split("##", 1)[0]
    warning_lines = [
        line for line in warnings_section.splitlines() if line.startswith("- WARNING:")
    ]
    assert len(warning_lines) == 1
    assert "`chancery`" in warning_lines[0]
    for court in COURT_ORDER:
        if court != "chancery":
            assert f"`{court}`" not in warning_lines[0]


def test_zero_page_court_does_not_raise_and_still_writes_the_report(tmp_path):
    """The run completes: the report lands on disk despite the warning. Req 19.5."""
    counts = {court: 5 for court in COURT_ORDER}
    counts["chancery"] = 0
    path = tmp_path / "ingest_report.md"

    write_report(make_run_stats(court_counts=counts), str(path))

    body = path.read_text(encoding="utf-8")
    assert "# Ingestion Run Report" in body
    assert "WARNING" in body and "`chancery`" in body


def test_full_coverage_run_reports_no_warnings():
    report = render_report(make_run_stats())

    assert "None. Every court has at least one indexed page." in report
    assert "- WARNING:" not in report
