"""Run outputs: generate broken_links.csv for the Courts team and the ingest_report.md run summary."""

from __future__ import annotations

import csv
import os
import sys
from datetime import datetime, timezone

from .config import BROKEN_LINKS_PATH, MIN_CHAR_COUNT, REPORT_PATH
from .models import FetchResult, RunStats

# Columns per Req 7.1. Deliberately narrower than the five columns in
# SCRAPING_CONTRACT.md §2: the spec pins this file to `url,reason,timestamp`, and
# a deliverable Amy's team reads by hand is better off without the extra fields.
BROKEN_LINKS_HEADER = ("url", "reason", "timestamp")

# FetchResult.status -> reason text when the fetcher left `failure_reason` empty.
# Soft-404 and hard failure wording is fixed by Req 7.2 and 7.3.
_REASON_BY_STATUS = {
    "soft_404": "soft-404",
    "hard_failure": "hard failure",
    "robots_blocked": "robots blocked",
    "cache_error": "cache read failure",
}


# --- Shared helpers ----------------------------------------------------------

def _utc_now_iso() -> str:
    """Current UTC time as ISO 8601 with seconds precision (contract §2 format)."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _ensure_parent_dir(path: str) -> None:
    """Create the output file's directory if it does not exist yet."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def _clean_cell(value: str) -> str:
    """Collapse whitespace inside a CSV cell.

    Failure reasons are built from HTML-derived text, so a stray newline or tab
    can smear one logical row across several lines in a spreadsheet. Squashing
    runs of whitespace keeps the deliverable readable.
    """
    return " ".join(value.split())


# --- broken_links.csv (Req 6.3, 7.1, 7.2, 7.3, 16.4) -------------------------

def _reason_for(result: FetchResult) -> str:
    """Reason column for one failed fetch.

    Prefers the fetcher's `failure_reason` because only the fetcher knows which
    soft-404 marker matched (Req 6.3, 7.3) or which HTTP status exhausted the
    retries. Falls back to a status-derived phrase so a row is never blank, and
    prefixes a bare soft-404 reason with `soft-404: ` if the fetcher recorded the
    marker alone.
    """
    reason = _clean_cell(result.failure_reason or "")
    status = result.status

    if not reason:
        return _REASON_BY_STATUS.get(status, status or "unknown failure")

    if status == "soft_404" and not reason.lower().startswith("soft-404"):
        return f"soft-404: {reason}"

    return reason


def write_broken_links(
    broken: list[FetchResult],
    path: str = BROKEN_LINKS_PATH,
) -> None:
    """Write `data/broken_links.csv`, one row per URL that never made the corpus.

    The header row is always written, even for a clean run with zero failures
    (Req 7.1) — an empty file and a missing file are indistinguishable to the
    verifier, and the Courts team should see a file that says "nothing broken"
    rather than no file at all.

    Rows cover every non-success outcome the fetcher records: soft-404s
    (Req 6.3, 7.3), retry-exhausted hard failures (Req 7.2), robots-blocked
    URLs, and unreadable cache entries (Req 16.4). Successful fetches are
    dropped defensively so a caller passing the full result list cannot leak
    working pages into a broken-links deliverable.

    The file is rewritten from scratch on every run, so a re-run of the same
    input produces the same file instead of accumulating duplicate rows.

    Args:
        broken: Failed fetches, normally `RunContext.broken_links`.
        path: Destination CSV path. Defaults to the configured location.
    """
    _ensure_parent_dir(path)

    rows = []
    for result in broken:
        if result.status == "ok":
            continue
        rows.append(
            (
                _clean_cell(result.url or result.canonical_url or ""),
                _reason_for(result),
                _clean_cell(result.fetched_at or "") or _utc_now_iso(),
            )
        )

    # newline="" is required by the csv module; lineterminator keeps the file on
    # plain "\n" endings instead of the module's default "\r\n".
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(BROKEN_LINKS_HEADER)
        writer.writerows(rows)


# --- ingest_report.md (Req 2.2, 5.2, 10.2, 14.2, 15.3, 19.x, 24.1) -----------

# Fixed display order for the seven court values (Req 19.4). Every one of these
# gets a row even at zero, so a court that dropped out of a run is visible as a
# `0` rather than as a missing line nobody notices. Order is by expected corpus
# share (jp is ~22 of 60 URLs) with the `general` fallback last.
COURT_ORDER = ("jp", "ccp", "family", "superior", "supreme", "chancery", "general")


def _md_cell(value: str) -> str:
    """Escape a value for use inside a Markdown table cell.

    Cells come from page titles and URLs, so a literal `|` would silently split
    one cell into two and shift every column after it.
    """
    return _clean_cell(str(value)).replace("|", "\\|")


def _table(header: tuple[str, ...], rows: list[tuple[str, ...]], empty: str) -> list[str]:
    """Render a Markdown table, or a single `empty` line when there are no rows."""
    if not rows:
        return [empty]

    lines = [
        "| " + " | ".join(header) + " |",
        "|" + "|".join("---" for _ in header) + "|",
    ]
    for row in rows:
        lines.append("| " + " | ".join(_md_cell(cell) for cell in row) + " |")
    return lines


def _court_rows(court_counts: dict[str, int]) -> list[tuple[str, int]]:
    """Page counts for all seven courts in fixed order, zeros included.

    Any unexpected court key still gets reported (appended, name-sorted) instead
    of being dropped — an unrecognised court means the extractor's derivation
    changed, and hiding it from the report would hide the regression.
    """
    rows = [(court, int(court_counts.get(court, 0))) for court in COURT_ORDER]
    extras = sorted(key for key in court_counts if key not in COURT_ORDER)
    rows.extend((court, int(court_counts[court])) for court in extras)
    return rows


def _zero_court_warnings(court_rows: list[tuple[str, int]]) -> list[str]:
    """One warning line per court with no indexed pages (Req 19.5).

    These are warnings, not failures. The assigned URL distribution is skewed —
    `chancery` has a single page — so one soft-404 can legitimately zero out a
    court. Naming the court is enough; the run still completes successfully.
    """
    return [
        f"No pages indexed for court `{court}` (0 pages). "
        "Coverage for this court is missing from the corpus."
        for court, count in court_rows
        if count == 0
    ]


def render_report(stats: RunStats) -> str:
    """Build the full `ingest_report.md` body from a `RunStats`.

    Split out from `write_report` so the report text can be inspected without
    touching the filesystem, and so a rendering bug surfaces separately from a
    write failure.

    Every `RunStats` field appears exactly once (Req 19.2): the fetch counters,
    robots-blocked skips (Req 2.2), host rewrites (Req 5.2), suspect pages
    (Req 10.2), chunk and token totals, the resolved embedding model (Req 14.2),
    embedding failures (Req 15.3), per-court and per-topic coverage (Req 19.3,
    19.4), and discovered links (Req 24.1).
    """
    court_rows = _court_rows(stats.court_counts)
    warnings = _zero_court_warnings(court_rows)

    lines: list[str] = [
        "# Ingestion Run Report",
        "",
        f"Generated: {_utc_now_iso()}",
        "",
        "## Warnings",
        "",
    ]

    if warnings:
        lines.extend(f"- WARNING: {warning}" for warning in warnings)
    else:
        lines.append("None. Every court has at least one indexed page.")

    lines.extend(["", "## Fetch Summary", ""])
    lines.extend(
        _table(
            ("Metric", "Count"),
            [
                ("Pages attempted", f"{stats.pages_attempted:,}"),
                ("Pages indexed", f"{stats.pages_indexed:,}"),
                ("Soft-404s", f"{stats.soft_404_count:,}"),
                ("Hard failures", f"{stats.hard_failure_count:,}"),
                ("Blocked by robots.txt", f"{stats.robots_blocked_count:,}"),
            ],
            "No fetch activity recorded.",
        )
    )

    lines.extend(["", "## Chunking and Embedding", ""])
    lines.extend(
        _table(
            ("Metric", "Value"),
            [
                ("Chunks written", f"{stats.chunk_count:,}"),
                ("Estimated total tokens", f"{stats.total_tokens:,}"),
                ("Embedding model", stats.embedding_model or "(none resolved)"),
                ("Embedding failures", f"{stats.embedding_failures:,}"),
            ],
            "No chunking activity recorded.",
        )
    )

    lines.extend(["", "## Coverage by Court", ""])
    lines.extend(
        _table(
            ("Court", "Pages"),
            [(court, f"{count:,}") for court, count in court_rows],
            "No court counts recorded.",
        )
    )

    lines.extend(["", "## Coverage by Topic", ""])
    for court, count in court_rows:
        topics = stats.topic_counts.get(court) or {}
        lines.extend([f"### {court}", ""])
        lines.extend(
            _table(
                ("Topic", "Pages"),
                [(topic, f"{topics[topic]:,}") for topic in sorted(topics)],
                f"No topics recorded for `{court}` ({count:,} pages).",
            )
        )
        lines.append("")

    lines.extend(["## Host Rewrites", ""])
    lines.extend(
        _table(
            ("Original URL", "Rewritten URL"),
            [(original, rewritten) for original, rewritten in stats.host_rewrites],
            "None. Every assigned URL already pointed at the production host.",
        )
    )

    lines.extend(["", "## Suspiciously Short Pages", ""])
    lines.extend(
        _table(
            ("URL", "Characters"),
            [(url, f"{char_count:,}") for url, char_count in stats.suspect_pages],
            f"None. Every indexed page had at least {MIN_CHAR_COUNT} characters.",
        )
    )

    # Reported even when empty, because "discovery ran and found nothing" and
    # "discovery never ran" must both be visible to the operator (Req 24.1).
    lines.extend(["", "## Discovered Links", ""])
    if stats.discovered_links:
        lines.extend(f"- {link}" for link in stats.discovered_links)
    else:
        lines.append("None. No new `/help/` links were discovered this run.")

    lines.append("")
    return "\n".join(lines)


def write_report(stats: RunStats, path: str = REPORT_PATH) -> None:
    """Write `data/ingest_report.md` for the run (Req 19.1).

    Called after every execution, successful or partial. Zero-page courts
    produce warnings inside the report and never raise (Req 19.5).

    A failure to render or write the report is swallowed and printed to stderr
    (design error table: "Run report write failure — Recoverable"). By the time
    the reporter runs, the corpus and vectors are already on disk; losing the
    summary is not worth discarding a completed run.

    Args:
        stats: Fully populated `RunStats` for the run.
        path: Destination Markdown path. Defaults to the configured location.
    """
    try:
        body = render_report(stats)
        _ensure_parent_dir(path)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)
    except Exception as exc:  # noqa: BLE001 - report failure must not end the run
        print(f"WARNING: could not write run report to {path}: {exc!r}", file=sys.stderr)
